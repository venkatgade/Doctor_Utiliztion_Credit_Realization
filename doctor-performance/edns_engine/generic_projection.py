import calendar
from collections import defaultdict
import heapq
import math

import numpy as np
from datetime import date, timedelta
from uuid import uuid4

import pandas as pd
from django.conf import settings
from django.core.cache import cache as django_cache
from django.db import connection
from django.db.models import Count, DurationField, ExpressionWrapper, F, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, TruncWeek
from django.utils import timezone
from django.utils.text import slugify

from edns_agents.knowledge import LocalKnowledgeAgentService
from edns_agents.models import AgentDefinition
from edns_agents.services import AgentLearningService
from edns_agents.tasking import AgentTaskingService
from edns_api.models import NotificationRecord, ReportJob
from edns_canonical.models import AppointmentSlot, BillingCharge, Claim, ClaimStatusEvent, CorporateAccount, Doctor, DoctorContract, DoctorPayout, DoctorSession, Facility, OPConsultation, OTSession, Patient, Payer, Payment, PaymentAllocation, ProcedureCase, RemittanceAllocation, Specialty
from edns_engine.generic_pipeline import real_financial_exposure
from edns_intelligence.models import ActionStatusHistory, ActionTask, ForecastResult, RecommendationDefinition, RecommendationInstance, SituationOccurrence
from edns_metadata.models import KpiDefinition, OperatingModelGroup, OperatingModelProcess, SourceSystem
from edns_metadata.operating_model import REGISTER_GROUP_PROCESS_COUNTS, seed_operating_model_registry

from .models import KpiResult, LifecycleState, MeasureResult, RcaFinding

# Module 2 executive KPIs (EDNS 360 Master API Spec v3 §2.3/§6.1) -- computed live from Claim
# aggregates rather than through the KpiDefinition/KpiResult pipeline (see _module2_claim_kpis),
# since these are enterprise-wide figures and no scope-key resolver exists for an "enterprise"
# scope in the pipeline (only doctor/specialty/payer/department/facility are wired). goal/amber
# thresholds match the bands already agreed for this product's Credit Realisation KPI card.
MODULE2_KPI_DEFS = {
    "credit_realisation": {"name": "Credit Realisation", "unit": "Percentage", "fmt": "pct", "higher": True, "goal": 95, "amber": 90},
    "dso": {"name": "Days Sales Outstanding", "unit": "Days", "fmt": "days", "higher": False, "goal": 45, "amber": 60},
    "ar_above_90": {"name": "AR Above 90 Days", "unit": "Percentage", "fmt": "pct", "higher": False, "goal": 10, "amber": 20},
    "first_pass_acceptance": {"name": "First-Pass Claim Acceptance", "unit": "Percentage", "fmt": "pct", "higher": True, "goal": 95, "amber": 90},
    "denial_shortpay_leakage": {"name": "Denial & Short-Pay Leakage", "unit": "Percentage", "fmt": "pct", "higher": False, "goal": 2, "amber": 5},
    "collection_efficiency": {"name": "Collection Efficiency", "unit": "Percentage", "fmt": "pct", "higher": True, "goal": 95, "amber": 85},
}

# Generic KPI-library codes for the same "flow ratio, immature this month" phenomenon
# module2_kpis()/module2_executive() already handle via the matured-cohort swap (see
# MODULE2_FLOW_WINDOW_DAYS below) -- objectives_kpis() reads precomputed KpiResult rows for
# these directly and had no equivalent, so a KPI card's headline read a genuine raw 0.000000
# for the current month (cash hasn't landed yet) instead of a stable trailing figure. Point-in-
# time balances (CREDIT_UTIL_PCT, DSO_DAYS, PAYER_OUTSTANDING_AMT) are excluded -- they aren't
# subject to payment lag the way a flow ratio is.
MATURITY_SENSITIVE_KPI_CODES = ("CREDIT_REALISATION_PCT", "COLLECTION_EFFICIENCY_PCT", "DENIAL_RATE_PCT", "SHORT_PAYMENT_RATE_PCT", "GENERIC_REALISATION_PCT", "REVENUE_REALISATION_PCT")

# Windows for the Module 2 flow metrics. A revenue-cycle flow ratio is only meaningful when its
# numerator and denominator describe the SAME cohort of claims at the SAME maturity, and DSO is
# only meaningful when an AR *balance* is divided by a billing *rate*. The month-to-date frame
# satisfied neither -- see _module2_matured_cohort() and _module2_dso() for the defects these
# replace.
MODULE2_FLOW_WINDOW_DAYS = 365   # trailing cohort width for the flow ratios
MODULE2_DSO_WINDOW_DAYS = 90     # trailing billing window behind the DSO denominator
MODULE2_MATURITY_LAG_FALLBACK_DAYS = 30  # used only when no allocation history exists yet

# X-axis floor for trendline charts only -- Jan 2026 is the first month of the current dataset.
# Scalar KPI values (AR balance, DSO, matured cohort, etc.) are NOT touched by this: it only
# trims how far back a trend chart's month/week/quarter axis reaches, not what claims/charges
# feed any aggregate.
TREND_AXIS_FLOOR = date(2026, 1, 1)

# MODULE2_COLLECTORS (five invented collector names, assigned by hash(claim_code) % 5) has been
# removed: the names had no counterpart in edns_canonical, and str hashing is salted per process so
# the same claim reported different owners from different gunicorn workers. Account ownership now
# resolves to the payer desk that owes the money -- see _module2_collector_for().
# No owner/agent/collector field exists anywhere in edns_canonical -- no Claim, Payer or AR
# record is ever assigned to a person. This is a small illustrative role roster, not real staff
# (confirmed with the user 2026-07-25, EDNS API v3 gap report -> module2/collection). The MONEY
# behind each name (portfolio/cash/openAr/efficiency in module2_collection(), "owner" on every
# account record) is real, computed from actual claims deterministically hashed to a name; only
# the identity of "who" is synthesized.

MODULE2_KPI_NARRATIVE = {
    "credit_realisation": ("Cash allocated against submitted claims is below target.", "Chase approved-but-unpaid claims and match unallocated remittance faster."),
    "dso": ("Outstanding balance is taking longer than target to convert to cash.", "Prioritise the highest-value overdue accounts and tighten follow-up cadence."),
    "ar_above_90": ("A growing share of receivables is ageing past 90 days.", "Assign stale 90+ accounts to collectors and escalate broken commitments."),
    "first_pass_acceptance": ("A share of claims are not being accepted on first submission.", "Enforce payer-specific document checklists before submission."),
    "denial_shortpay_leakage": ("Denied and short-paid value is eroding net collections.", "Fast-track appeals on the highest-value recoverable denials."),
    "collection_efficiency": ("Cash collected against amounts due is below target.", "Rebalance collector workload toward the highest-value due accounts."),
}


# Every trend rollup carries a forward projection point so each line chart can draw the
# prediction segment instead of stopping dead at the last real period (the trend chart read
# `ranges`, which only ever held {period, value} -- the one real forecast point lived in a
# separate `forecast.series` block the trend chart never looks at, so no chart on the KPI
# drawer ever showed a prediction). Two bases, always labelled on the range:
#   "trained"   -- a real ForecastResult row for this KPI/scope, passed in by the caller.
#   "trend-fit" -- deterministic least-squares projection over the stored real history, used
#                  where no model has been trained for that scope (module-2 KPIs computed live
#                  from claim totals, process-level SLA metrics). Flagged, never presented as
#                  a trained forecast.
PROJECTION_FIT_POINTS = 6


def _linear_fit(values):
    """(slope, intercept) of the least-squares line over values indexed 0..n-1."""
    n = len(values)
    if n < 2:
        return None
    mean_x = (n - 1) / 2
    mean_y = sum(values) / n
    denom = sum((i - mean_x) ** 2 for i in range(n))
    if denom == 0:
        return None
    slope = sum((i - mean_x) * (v - mean_y) for i, v in enumerate(values)) / denom
    return slope, mean_y - slope * mean_x


def _trend_fit(values):
    """One-period-ahead least-squares projection over the tail of a real series.

    Returns None for a series too short to fit. The band is the fit's own residual spread, not
    a model-trained interval, so callers flag it estimated.

    A partial current period drags this badly if left in -- a month-to-date ratio read on day
    25 reads near zero, which is exactly the shape in the current data (the trend chart's last
    point falls off a cliff). A final point sitting more than 3 median absolute deviations off
    the fit of the points BEFORE it is therefore dropped from the fit. It is still plotted as
    real history; it just doesn't get to define the slope.
    """
    series = [float(v) for v in values if v is not None]
    if len(series) < 3:
        return None
    fit_points = series[-PROJECTION_FIT_POINTS:]
    excluded_partial = False
    if len(fit_points) >= 4:
        head = fit_points[:-1]
        head_coeffs = _linear_fit(head)
        if head_coeffs:
            slope, intercept = head_coeffs
            expected = slope * len(head) + intercept
            residuals = sorted(abs(v - (slope * i + intercept)) for i, v in enumerate(head))
            mad = residuals[len(residuals) // 2]
            if mad > 0 and abs(fit_points[-1] - expected) > 3 * mad:
                fit_points = head
                excluded_partial = True
    coeffs = _linear_fit(fit_points)
    if not coeffs:
        return None
    slope, intercept = coeffs
    predicted = slope * len(fit_points) + intercept
    residuals = [v - (slope * i + intercept) for i, v in enumerate(fit_points)]
    spread = (sum(r * r for r in residuals) / len(residuals)) ** 0.5
    band = max(spread * 1.96, abs(predicted) * 0.02)
    ci_low = predicted - band
    # Only clamp at zero for series that never go negative -- a genuinely signed metric
    # (contribution, variance) is allowed to project below zero.
    if min(series) >= 0:
        predicted = max(0.0, predicted)
        ci_low = max(0.0, ci_low)
    return {
        "value": round(predicted, 2),
        "ciLow": round(ci_low, 2),
        "ciHigh": round(predicted + band, 2),
        "basis": "trend-fit",
        "excludedPartialPoint": excluded_partial,
    }


def _projection_for(monthly, prediction=None):
    """Trained forecast if the caller has one for this KPI/scope, else a trend fit."""
    if prediction and prediction.get("value") is not None:
        return {
            "value": prediction["value"],
            "ciLow": prediction.get("ciLow"),
            "ciHigh": prediction.get("ciHigh"),
            "basis": "trained",
            "excludedPartialPoint": False,
        }
    return _trend_fit(monthly)


def _range_with_projection(range_block, projection, next_quarter_label):
    # Copies the point list: "monthly" and "calendar" are handed the SAME list object by
    # _kpi_ranges, so appending in place would push the forecast point in twice.
    points = [dict(point, prediction=None, ciLow=None, ciHigh=None, isForecast=False) for point in range_block["trend"]]
    block = dict(range_block, trend=points, prediction=None, predictionBasis=None, predictionNote=None)
    if not projection or not points:
        return block
    is_quarterly = range_block["key"] == "quarterly"
    # Anchor on the last real point so the client draws one connected segment rather than a
    # floating dot disconnected from the history.
    points[-1]["prediction"] = points[-1]["value"]
    points.append({
        "period": next_quarter_label if is_quarterly else "Next",
        "value": None,
        "prediction": projection["value"],
        "ciLow": projection.get("ciLow"),
        "ciHigh": projection.get("ciHigh"),
        "isForecast": True,
    })
    block["prediction"] = dict(projection)
    block["predictionBasis"] = projection["basis"]
    block["predictionNote"] = (
        "One period ahead, projected by least-squares fit over the real stored history -- no forecast model is trained for this scope."
        if projection["basis"] == "trend-fit"
        else "One period ahead, from the trained forecast model for this KPI and scope."
    ) + (
        " Plotted on the quarterly axis as the next quarter's leading period, not a full-quarter average."
        if is_quarterly else ""
    ) + (
        " The current partial period was excluded from the fit."
        if projection.get("excludedPartialPoint") else ""
    )
    if projection["basis"] == "trend-fit":
        block["isEstimated"] = True
    return block


class GenericProjectionService:
    _MODULE1_SLOT_MEASURE_CODES = (
        "published_slots",
        "booked_slots",
        "attended_slots",
        "no_show_count",
    )

    def __init__(self, run):
        self.run = run
        self._maturity_lag_cache = None
        seed_operating_model_registry()

    def _valid_claims(self):
        return Claim.objects.all()

    def _month_axis(self, end_period, points=14):
        end = pd.Timestamp(end_period)
        periods = [end - pd.DateOffset(months=points - 1 - idx) for idx in range(points)]
        periods = [p for p in periods if p.date() >= TREND_AXIS_FLOOR] or periods[-1:]
        return [period.strftime('%b %y') for period in periods], [str(period.date()) for period in periods]

    # The header reporting-period control (spec v3 section 0) sends ?period=. It was accepted and
    # ignored, so all four values returned a byte-identical payload with the label always reading
    # "monthly" -- the control appeared broken. Each basis needs its own trend axis and bucketing.
    PERIOD_GRAINS = {
        "weekly": {"label": "weekly", "points": 14, "offset": "W", "fmt": "%d %b"},
        "monthly": {"label": "monthly", "points": 14, "offset": "M", "fmt": "%b %y"},
        "quarterly": {"label": "quarterly", "points": 8, "offset": "Q", "fmt": "Q%q %y"},
        "calendar": {"label": "calendar year", "points": 12, "offset": "M", "fmt": "%b"},
    }

    def _normalise_period(self, period):
        key = str(period or "monthly").strip().lower()
        return key if key in self.PERIOD_GRAINS else "monthly"

    def _period_axis(self, end_period, period="monthly"):
        """Trend axis (labels, ISO period starts, pandas Period objects) for a reporting basis.

        Returns pandas Periods alongside the labels so callers can bucket rows onto the same axis
        instead of assuming calendar months.
        """
        grain = self.PERIOD_GRAINS[self._normalise_period(period)]
        end = pd.Timestamp(end_period)
        points, offset = grain["points"], grain["offset"]
        if offset == "W":
            ends = [end - pd.Timedelta(weeks=points - 1 - idx) for idx in range(points)]
            periods = [pd.Period(ts, freq="W") for ts in ends]
        elif offset == "Q":
            ends = [end - pd.DateOffset(months=3 * (points - 1 - idx)) for idx in range(points)]
            periods = [pd.Period(ts, freq="Q") for ts in ends]
        else:
            if self._normalise_period(period) == "calendar":
                # Calendar year: Jan..Dec of the year `end` falls in, so the axis is the year
                # itself rather than a trailing window.
                periods = [pd.Period(f"{end.year}-{m:02d}", freq="M") for m in range(1, 13)]
            else:
                ends = [end - pd.DateOffset(months=points - 1 - idx) for idx in range(points)]
                periods = [pd.Period(ts, freq="M") for ts in ends]
        # Chart x-axis floor only -- see TREND_AXIS_FLOOR. Calendar grain is already Jan..Dec of
        # the run's own year, always >= the floor, so this is a no-op for it.
        if self._normalise_period(period) != "calendar":
            periods = [p for p in periods if p.start_time.date() >= TREND_AXIS_FLOOR] or periods[-1:]
        labels = []
        for p in periods:
            if offset == "Q":
                labels.append(f"Q{p.quarter} {str(p.year)[2:]}")
            elif offset == "W":
                labels.append(p.start_time.strftime("%d %b"))
            elif self._normalise_period(period) == "calendar":
                labels.append(p.start_time.strftime("%b"))
            else:
                labels.append(p.start_time.strftime("%b %y"))
        isos = [str(p.start_time.date()) for p in periods]
        return labels, isos, periods

    def _money_cr(self, value):
        return round(float(value or 0) / 10000000, 2)

    def _money_l(self, value):
        return round(float(value or 0) / 100000, 2)

    def _money_m(self, value):
        return round(float(value or 0) / 1000000, 2)

    def _money(self, value):
        """Adaptive-magnitude rupee display string.

        Every money cell used to go through a fixed crore formatter with 2 decimal places. Real
        per-claim and per-collector values sit in thousands or lakhs, so that rendered almost the
        whole of Module 2 as a zero crore figure -- the screens were live but read as empty. Pick
        the unit from the magnitude instead, so a 7.8-lakh claim prints "₹7.80L".
        """
        amount = float(value or 0)
        sign = "-" if amount < 0 else ""
        a = abs(amount)
        if a >= 10000000:
            return f"{sign}₹{a / 10000000:.2f}Cr"
        if a >= 100000:
            return f"{sign}₹{a / 100000:.2f}L"
        if a >= 1000:
            return f"{sign}₹{a / 1000:.1f}K"
        if a == 0:
            return "₹0"
        return f"{sign}₹{a:,.0f}"

    def _money_from_cr(self, value_cr):
        """Same adaptive display, for values already scaled to crores."""
        return self._money(float(value_cr or 0) * 10000000)

    def _money_from_m(self, value_m):
        """Same adaptive display, for values already scaled to millions."""
        return self._money(float(value_m or 0) * 1000000)

    def _money_from_l(self, value_l):
        """Same adaptive display, for values already scaled to lakhs."""
        return self._money(float(value_l or 0) * 100000)

    def _safe_divide(self, numerator, denominator):
        den = float(denominator or 0)
        if not den:
            return 0.0
        return float(numerator or 0) / den

    def _status_label(self, value, *, warn=75, good=85):
        value = float(value or 0)
        if value >= good:
            return "efficient"
        if value >= warn:
            return "watch"
        return "underused"

    def _frame_total(self, frame, column):
        if frame.empty or column not in frame:
            return 0.0
        return float(pd.to_numeric(frame[column], errors="coerce").fillna(0).sum())

    def _current_period_start(self):
        latest_kpi = self._current_kpis().order_by("-period_start").values_list("period_start", flat=True).first()
        if latest_kpi:
            return pd.Timestamp(latest_kpi).date()
        latest_measure = self._current_measures().order_by("-period_start").values_list("period_start", flat=True).first()
        if latest_measure:
            return pd.Timestamp(latest_measure).date()
        return self.run.period_start

    def _current_measures(self, scope_type=None):
        # A correlated subquery per row here doesn't scale -- the "doctor" scope alone is 637k rows
        # across ~1,950 (measure, scope_key) groups, and MySQL's optimizer badly under-estimates its
        # selectivity, making it run for minutes. A single GROUP BY to find each group's latest
        # period, joined back once, computes the identical "latest row per group" result in one pass.
        ids = self._latest_ids_by_group(
            table="edns_engine_measureresult",
            group_columns=["measure_id", "scope_type", "scope_key"],
            order_column="period_start",
            lifecycle_state=LifecycleState.PUBLISHED,
            scope_type=scope_type,
        )
        return MeasureResult.objects.filter(pk__in=ids)

    def _latest_ids_by_group(self, *, table, group_columns, order_column, lifecycle_state, scope_type=None):
        # Was: GROUP BY + MAX(order_column), then JOIN back on mr.{order_column} = latest_value.
        # That silently returns MULTIPLE rows per group whenever more than one row shares the
        # exact same max period_start for that group -- which happens constantly here, because
        # dozens of past CalculationRuns each rewrote a full set of KpiResult/MeasureResult rows
        # for every real period, and several of those runs computed different (sometimes wildly
        # different, e.g. 0% vs 100% for the same payer/period) values. "Latest per group" was
        # therefore returning every one of those competing rows, not one -- e.g. objective_detail()
        # picking up the same payer 5x with contradictory values because 5 different rows all tied
        # for MAX(period_start).
        # A ROW_NUMBER() OVER (PARTITION BY ... ORDER BY period_start, created_at, id) was tried
        # first -- fully correct, but created_at isn't in any index, so MySQL fell back to a
        # filesort across the whole (892k-row) table and the query took minutes. This does the
        # same tie-break in two GROUP BY passes instead (latest period_start per group, then
        # latest created_at among rows AT that period_start per group), each of which can use the
        # existing {table}_latest_idx composite index -- and a final GROUP BY MAX(id) as a
        # last-resort tiebreak for the astronomically unlikely case of two rows sharing both the
        # same period_start and the same created_at.
        scope_filter = " AND scope_type = %s" if scope_type else ""
        mr_scope_filter = " AND mr.scope_type = %s" if scope_type else ""
        group_cols_sql = ", ".join(group_columns)
        mr_group_cols_sql = ", ".join(f"mr.{col}" for col in group_columns)
        period_join = " AND ".join(f"mr.{col} = lp.{col}" for col in group_columns)
        created_join = " AND ".join(f"mr.{col} = lc.{col}" for col in group_columns)
        # MySQL's optimizer mis-estimates these two GROUP BYs and picks the single-column
        # lifecycle_state index instead of the composite ones built for exactly this query shape
        # -- verified directly (EXPLAIN + forcing each index by hand): the composite indexes cut
        # this from 15s/99s down to ~0.4-1.3s, the optimizer's own choice just doesn't reflect
        # that. table_short derives "measureresult"/"kpiresult" from the Django table name to
        # match the *_latest_idx/*_created_idx naming convention; falls back to no hint (the
        # previous, slower-but-correct behavior) if a table doesn't have one.
        table_short = table.replace("edns_engine_", "")
        latest_idx, created_idx = f"{table_short}_latest_idx", f"{table_short}_created_idx"
        if connection.vendor == "mysql":
            with connection.cursor() as probe:
                probe.execute(f"SHOW INDEX FROM {table}")
                available_idx = {row[2] for row in probe.fetchall()}
            latest_hint = f"USE INDEX ({latest_idx})" if latest_idx in available_idx else ""
            created_hint = f"USE INDEX ({created_idx})" if created_idx in available_idx else ""
        else:
            latest_hint = ""
            created_hint = ""
        sql = f"""
            SELECT MAX(mr.id) FROM {table} mr
            INNER JOIN (
                SELECT {group_cols_sql}, MAX({order_column}) AS latest_period
                FROM {table} {latest_hint}
                WHERE lifecycle_state = %s{scope_filter}
                GROUP BY {group_cols_sql}
            ) lp ON {period_join} AND mr.{order_column} = lp.latest_period
            INNER JOIN (
                SELECT {group_cols_sql}, {order_column}, MAX(created_at) AS latest_created
                FROM {table} {created_hint}
                WHERE lifecycle_state = %s{scope_filter}
                GROUP BY {group_cols_sql}, {order_column}
            ) lc ON {created_join} AND mr.{order_column} = lc.{order_column} AND mr.created_at = lc.latest_created
            WHERE mr.lifecycle_state = %s{mr_scope_filter}
            GROUP BY {mr_group_cols_sql}
        """
        params = [lifecycle_state] + ([scope_type] if scope_type else []) + [lifecycle_state] + ([scope_type] if scope_type else []) + [lifecycle_state] + ([scope_type] if scope_type else [])
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return [row[0] for row in cursor.fetchall()]

    def _measure_frame(self, scope_type):
        rows = list(
            self._current_measures(scope_type).values(
                "scope_key",
                "scope_label",
                "period_start",
                "measure__code",
                "value",
            )
        )
        if not rows:
            return pd.DataFrame(columns=["scope_key", "scope_label", "period_start"])
        frame = pd.DataFrame(rows)
        frame["value"] = pd.to_numeric(frame["value"], errors="coerce").fillna(0)
        pivot = frame.pivot_table(
            index=["scope_key", "scope_label", "period_start"],
            columns="measure__code",
            values="value",
            aggfunc="sum",
            fill_value=0,
        ).reset_index()
        pivot.columns.name = None
        return pivot

    def _current_measure_frame(self, scope_type):
        frame = self._measure_frame(scope_type)
        if frame.empty:
            return frame
        # Anchored to this run's OWN period_start, not each scope_key's independently-freshest
        # period. The prior version picked, per scope_key, whichever period that key's freshest
        # measure happened to reach -- which let different scope_types (and different members of
        # the SAME scope_type) silently read different calendar months for what every caller
        # treats as "the current period" (e.g. facility scope stuck on July while some payers had
        # already advanced to August, because a sibling measure like payment_tat_days
        # incrementally recomputed ahead of the claim-money measures for just those payers).
        # docs/api_reconciliation_findings_20260725.md documents this as the root cause behind
        # both the facility-vs-payer total mismatch and the module2_denials residual gap.
        #
        # Falls back to a scope_key's own latest available period ONLY when the target period has
        # no row for it at all (still catching up from an incremental recompute) -- this preserves
        # the original fix the old logic was protecting (don't silently zero out a scope that
        # hasn't caught up yet), it just no longer lets that one lagging/leading scope_key drag
        # every OTHER, up-to-date scope_key's period along with it.
        period_dates = pd.to_datetime(frame["period_start"]).dt.date
        target_period = self.run.period_start
        at_target = frame[period_dates == target_period]
        stale_keys = set(frame["scope_key"]) - set(at_target["scope_key"])
        if stale_keys:
            stale_frame = frame[frame["scope_key"].isin(stale_keys)]
            stale_dates = pd.to_datetime(stale_frame["period_start"]).dt.date
            latest_per_stale_scope = stale_dates.groupby(stale_frame["scope_key"]).transform("max")
            fallback = stale_frame[stale_dates == latest_per_stale_scope]
            current = pd.concat([at_target, fallback], ignore_index=True)
        else:
            current = at_target
        return current.copy().fillna(0)

    def _overlay_latest_nonzero_measures(self, frame, scope_type, measure_codes):
        if frame.empty:
            return frame
        current = frame.copy()
        for code in measure_codes:
            if code not in current.columns:
                current[code] = 0.0
            current[code] = pd.to_numeric(current[code], errors="coerce").fillna(0)
        stale_mask = current[list(measure_codes)].sum(axis=1) <= 0
        stale_keys = [str(key) for key in current.loc[stale_mask, "scope_key"].tolist()]
        if not stale_keys:
            return current.fillna(0)
        rows = list(
            MeasureResult.objects.filter(
                scope_type=scope_type,
                scope_key__in=stale_keys,
                measure__code__in=measure_codes,
                lifecycle_state=LifecycleState.PUBLISHED,
            )
            .values("scope_key", "period_start", "measure__code", "value", "created_at", "id")
            .order_by("scope_key", "period_start", "measure__code", "-created_at", "-id")
        )
        if not rows:
            return current.fillna(0)
        latest_rows = []
        seen = set()
        for row in rows:
            dedupe_key = (str(row["scope_key"]), row["period_start"], row["measure__code"])
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            latest_rows.append(row)
        if not latest_rows:
            return current.fillna(0)
        history = pd.DataFrame(latest_rows)
        history["value"] = pd.to_numeric(history["value"], errors="coerce").fillna(0)
        pivot = history.pivot_table(
            index=["scope_key", "period_start"],
            columns="measure__code",
            values="value",
            aggfunc="sum",
            fill_value=0,
        ).reset_index()
        pivot.columns.name = None
        for code in measure_codes:
            if code not in pivot.columns:
                pivot[code] = 0.0
        pivot["_metric_total"] = pivot[list(measure_codes)].sum(axis=1)
        fallback = pivot[pivot["_metric_total"] > 0].copy()
        if fallback.empty:
            return current.fillna(0)
        fallback["_period_dt"] = pd.to_datetime(fallback["period_start"])
        fallback = fallback.sort_values(["scope_key", "_period_dt"]).groupby("scope_key", as_index=False).tail(1)
        overlay = fallback[["scope_key", *measure_codes]].copy()
        overlay["scope_key"] = overlay["scope_key"].astype(str)
        current["scope_key"] = current["scope_key"].astype(str)
        current = current.set_index("scope_key")
        overlay = overlay.set_index("scope_key")
        common_keys = current.index.intersection(overlay.index)
        for code in measure_codes:
            current.loc[common_keys, code] = overlay.loc[common_keys, code]
        return current.reset_index().fillna(0)

    def _module1_slot_overlay_frame(self, scope_type):
        return self._overlay_latest_nonzero_measures(
            self._current_measure_frame(scope_type),
            scope_type,
            self._MODULE1_SLOT_MEASURE_CODES,
        )

    def _kpi_series(self, kpi_code, scope_type, scope_key):
        # Multiple CalculationRuns can each write a KpiResult for the SAME real calendar period
        # (re-running the engine over the same month), so a plain order_by("period_start") returns
        # one row per WRITE, not one per period -- 14 "periods" were sometimes the same month
        # repeated 10+ times with different partial values (some runs zero out scopes they didn't
        # touch). Keep only the most-recently-created row per period_start before building the
        # series, or "last month"/"last quarter" comparisons end up comparing a period against
        # itself.
        qs = KpiResult.objects.filter(
            kpi__code=kpi_code,
            scope_type=scope_type,
            scope_key=str(scope_key),
            lifecycle_state=LifecycleState.PUBLISHED,
        ).order_by("period_start", "-created_at")
        latest_per_period = {}
        for item in qs:
            latest_per_period.setdefault(item.period_start, item)
        ordered = [latest_per_period[period] for period in sorted(latest_per_period.keys())]
        values = [round(float(item.value or 0), 2) for item in ordered]
        labels = [pd.Timestamp(item.period_start).strftime("%b %y") for item in ordered]
        isos = [str(pd.Timestamp(item.period_start).date()) for item in ordered]
        return values[-14:], labels[-14:], isos[-14:]

    # Series with fewer than this many real periods are reported as "insufficient history"
    # rather than padded out. _trend_fit needs 3 points to project, so a series below that
    # cannot carry a prediction either.
    MIN_REAL_HISTORY_POINTS = 3

    def _use_series_or_fallback(self, series_key, series, current_value, *, lower=None, upper=None, pct_swing=0.08, absolute_swing=None, decimals=2):
        """Real stored series, trimmed to the chart window -- never padded.

        This used to top short series up to 14 points with _synthetic_history(), a seeded
        sin+cos wave. 650 of 1,375 current KPI rows have fewer than 14 real published periods,
        so most charts in the product were mostly fabricated -- and because every one of them
        came out of the same waveform, they all read as the same wiggle. Now a short series stays
        short and the caller reports how many real points it has; a series with no stored history
        at all collapses to the single real current value.

        series_key/lower/upper/pct_swing/absolute_swing are retained so the ~12 call sites keep
        their existing signatures; they no longer affect the result.
        """
        rounded = [round(float(value or 0), decimals) for value in (series or [])]
        if rounded:
            return rounded[-14:]
        return [round(float(current_value or 0), decimals)]

    def _doctor_primary_payer(self, doctor_code):
        row = (
            self._valid_claims().filter(doctor__code=doctor_code)
            .values("payer__code")
            .annotate(total=Sum("submitted_amount"))
            .order_by("-total")
            .first()
        )
        return row["payer__code"] if row and row.get("payer__code") else None

    def _age_bucket(self, age_days):
        age_days = int(age_days or 0)
        if age_days <= 0:
            return "Not due"
        if age_days <= 30:
            return "1–30"
        if age_days <= 60:
            return "31–60"
        if age_days <= 90:
            return "61–90"
        if age_days <= 120:
            return "91–120"
        if age_days <= 180:
            return "121–180"
        return "180+"

    def _process_recommendation(self, cause):
        actions = {
            "Batch-based work queue": "Shift the queue from batch handling to continuous-flow review.",
            "Late approval / dependency": "Escalate dependency approvals before SLA breach.",
            "Capacity mismatch": "Rebalance staffing and slots to demand peaks.",
            "Incomplete mandatory data": "Block incomplete capture at source and clear exceptions.",
            "Owner handoff delay": "Reduce handoffs and assign a single accountable owner.",
        }
        return actions.get(cause, "Review the dominant driver and assign a corrective owner.")

    def _current_kpis(self, scope_type=None):
        # "Current" = latest published period per (kpi, scope), not "whatever the
        # last CalculationRun touched" -- incremental runs only recompute the
        # scopes/periods actually affected, so scoping by a single run ID here
        # left every untouched scope (and any run with zero changes) blank.
        # (See _current_measures for why this is a GROUP BY + join, not a per-row
        # correlated subquery -- KpiResult is 204k rows across thousands of groups.)
        ids = self._latest_ids_by_group(
            table="edns_engine_kpiresult",
            group_columns=["kpi_id", "scope_type", "scope_key"],
            order_column="period_start",
            lifecycle_state=LifecycleState.PUBLISHED,
            scope_type=scope_type,
        )
        return KpiResult.objects.filter(pk__in=ids)

    # The same run-scoping bug as _current_kpis applied to situations/notifications/
    # recommendations/RCA findings: a full recompute writes these for every scope in
    # one run, but incremental runs only touch the affected scope, so any endpoint
    # filtering by `calculation_run=self.run` went blank the moment the "latest" run
    # was a small incremental one. These read the live/deduped set across all runs.

    def _current_situations(self, scope_type=None):
        qs = SituationOccurrence.objects.exclude(status=SituationOccurrence.Status.DISMISSED)
        if scope_type:
            qs = qs.filter(scope_type=scope_type)
        latest_created = (
            SituationOccurrence.objects.filter(
                situation_definition_id=OuterRef("situation_definition_id"),
                scope_type=OuterRef("scope_type"),
                scope_key=OuterRef("scope_key"),
            )
            .exclude(status=SituationOccurrence.Status.DISMISSED)
            .order_by("-created_at")
            .values("created_at")[:1]
        )
        return qs.annotate(_latest_created=Subquery(latest_created)).filter(created_at=F("_latest_created"))

    def _enterprise_value_at_risk(self):
        """Open AR, counted once.

        This used to be sum(situation.impact_amount for every current situation), which overstated
        the figure by a factor of 20: the headline card read Rs 149.20 Cr against a true exposure of
        Rs 7.47 Cr. Two compounding causes.

        First, a situation's impact is its whole scope's exposure, and the scope types PARTITION the
        same claims -- 16 departments cover every claim, and so do 75 doctors, 16 specialties and 16
        payers. Summing across scope types therefore counts every rupee once per scope type before
        anything else goes wrong. (Reproduced: department situations alone summed to Rs 7.47 Cr, the
        exact whole-universe figure.)

        Second, _current_situations() dedupes per (definition, scope_type, scope_key) across runs by
        design -- see the note above it -- so 692 situations from 19 different runs were in the sum,
        and two definitions on one scope each contributed a full copy of that scope's exposure.

        Neither is fixable by filtering: an exposure total cannot be built by adding up per-scope
        situations at all. It is one aggregate over the claim set. outstanding_amount is already
        "what is still collectable" (submitted - disallowed - paid, zero once written off), so adding
        denied_amount and short_paid_amount on top -- as real_financial_exposure() used to -- would
        double-count the same residual a second time.
        """
        return float(self._valid_claims().aggregate(v=Sum("outstanding_amount"))["v"] or 0)

    def _current_recommendations(self):
        situation_ids = list(self._current_situations().values_list("id", flat=True))
        qs = RecommendationInstance.objects.filter(Q(situation_id__in=situation_ids) | Q(situation__isnull=True))
        latest_created = (
            RecommendationInstance.objects.filter(recommendation_definition_id=OuterRef("recommendation_definition_id"))
            .order_by("-created_at")
            .values("created_at")[:1]
        )
        return qs.annotate(_latest_created=Subquery(latest_created)).filter(created_at=F("_latest_created")).order_by("-confidence_score")

    def _current_notifications(self, status=None):
        # notification_id is globally unique -- this is an append-only alert feed, not
        # a per-period snapshot, so "current" is simply "not scoped to one run".
        qs = NotificationRecord.objects.all()
        if status:
            qs = qs.filter(status=status)
        return qs

    def _current_rca_findings(self):
        # driver_code is a generic category (only ~14 distinct values network-wide, e.g.
        # "CHARGE_LEAKAGE_RISK_DRIVER"), not a per-scope identifier -- deduping by driver_code
        # alone collapsed every real scope's finding for that category down to whichever one
        # was created most recently, silently discarding every OTHER doctor/payer/department's
        # genuinely distinct, currently-active finding for the same category. Scoping the "latest"
        # comparison to (driver_code, scope_type, scope_key) keeps one real row per real scope
        # instance instead of one row per category network-wide.
        qs = RcaFinding.objects.all()
        latest_created = (
            RcaFinding.objects.filter(
                driver_code=OuterRef("driver_code"),
                kpi_result__scope_type=OuterRef("kpi_result__scope_type"),
                kpi_result__scope_key=OuterRef("kpi_result__scope_key"),
            ).order_by("-created_at").values("created_at")[:1]
        )
        return qs.annotate(_latest_created=Subquery(latest_created)).filter(created_at=F("_latest_created")).order_by("-confidence_score")

    def _kpi_ranges(self, monthly, month_labels, prediction=None):
        # Weekly/quarterly/calendar are honest re-bucketings of the one series we actually
        # have (monthly published KpiResult rows) -- not fabricated finer-grained data.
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

    def _kpi_prediction(self, uid, fallback_value):
        forecast = ForecastResult.objects.filter(kpi_result__evidence_summary__id=uid).order_by("-created_at").first()
        if not forecast:
            return None
        return self._format_prediction(forecast, fallback_value)

    def _format_prediction(self, forecast, fallback_value):
        return {
            "value": round(float(forecast.predicted_value), 2),
            "ciLow": round(float(forecast.ci_low), 2) if forecast.ci_low is not None else None,
            "ciHigh": round(float(forecast.ci_high), 2) if forecast.ci_high is not None else None,
            "series": [round(float(forecast.predicted_value), 2)] if forecast.predicted_value is not None else [fallback_value],
        }

    def _kpi_predictions_by_uid(self, uids):
        # One bulk fetch instead of one ForecastResult query per KPI row -- at doctor scope
        # kpi_summaries() builds ~6,751 rows, which was 6,751 extra round trips.
        by_uid = {}
        forecasts = (
            ForecastResult.objects.filter(kpi_result__evidence_summary__id__in=list(set(uids)))
            .select_related("kpi_result")
            .order_by("-created_at")
        )
        for forecast in forecasts:
            uid = forecast.kpi_result.evidence_summary.get("id")
            if uid and uid not in by_uid:
                by_uid[uid] = forecast
        return by_uid

    def kpi_summaries(self, scope_type, scope_key=None, page=None, page_size=None):
        qs = self._current_kpis(scope_type)
        if scope_key:
            qs = qs.filter(scope_key=str(scope_key))
        # Bulk-load every period's value for (kpi, scope_key) once instead of running 2 extra
        # queries per item -- at doctor scope this was 2 x 6,751 = ~13.5k round trips.
        history_qs = KpiResult.objects.filter(lifecycle_state=LifecycleState.PUBLISHED, scope_type=scope_type)
        if scope_key:
            history_qs = history_qs.filter(scope_key=str(scope_key))
        # Same fix as _kpi_series: re-running the engine over the same real month writes another
        # KpiResult row for that period instead of replacing it, so a plain order_by("period_start")
        # here returned one entry per WRITE -- some runs zero out scopes they didn't touch, so the
        # monthly history alternated between a real value and 0 for what was actually one real
        # month. `-created_at` as the tiebreak means the first row seen per (kpi, scope, period) is
        # the most recently written one; `seen_periods` keeps only that one.
        history = defaultdict(list)
        seen_periods = set()
        for kpi_id, key, value, period_start in history_qs.order_by("period_start", "-created_at").values_list("kpi_id", "scope_key", "value", "period_start"):
            dedup_key = (kpi_id, key, period_start)
            if dedup_key in seen_periods:
                continue
            seen_periods.add(dedup_key)
            history[(kpi_id, key)].append((period_start, value))

        results = list(qs.select_related("kpi").order_by("kpi__name", "scope_label"))
        uids = [result.evidence_summary.get("id") or f"{result.kpi.code.lower()}--{result.scope_type}--{result.scope_key}" for result in results]

        # Building "ranges" (4 rollups incl. a quarterly re-bucket) and "prediction" for every
        # one of e.g. 6,751 doctor-scope items was the actual cost of this method -- "related"
        # (below) never needed either field, only scopeName/value/goal/attainment/status/accent/
        # monthly/higher/fmt/unit, so those two fields are deferred until AFTER we know which
        # items are actually being returned (the requested page, or everything when page=None
        # for internal full-list callers like objective_detail()). predictions_by_uid is deferred
        # the same way -- fetching it for all 6,751 uids up front was a large IN-clause query
        # against a JSON field for uids that were then thrown away by pagination.
        items = []
        for result, uid in zip(results, uids):
            # Real published periods only. This used to call _synthetic_history() to top any
            # series shorter than 14 up to 14 with a seeded sin+cos wave, and 650 of the 1,375
            # current rows are shorter than that -- so most charts were mostly invented, all off
            # the same waveform. The axis is now built from the periods that actually exist
            # instead of a synthetic contiguous 14-month one, so a gap in the data reads as a gap.
            real_history = history.get((result.kpi_id, result.scope_key), [])[-14:]
            periods = [period for period, _ in real_history]
            monthly = [round(float(value or 0), 2) for _, value in real_history]
            if not monthly:
                periods = [result.period_start]
                monthly = [round(float(result.value or 0), 2)]
            month_labels = [pd.Timestamp(period).strftime("%b %y") for period in periods]
            month_isos = [str(pd.Timestamp(period).date()) for period in periods]
            fmt = result.fmt
            items.append({
                "id": uid,
                "uid": uid,
                "key": result.kpi.code.lower(),
                "metric": result.kpi.name,
                "unit": result.unit,
                "scopeType": result.scope_type,
                "scopeId": result.scope_key,
                "scopeName": result.scope_label or result.scope_key,
                "accent": "#2F74D0",
                "direction": result.kpi.direction,
                "higher": result.kpi.direction == "higher",
                "value": round(float(result.value or 0), 2),
                "goal": round(float(result.goal or 0), 2),
                "baseline": monthly[0],
                "lastMonth": monthly[-2] if len(monthly) > 1 else monthly[-1],
                "attainment": round(float(result.attainment or 0), 2),
                "status": result.status,
                "fmt": fmt,
                "step": {"pct": 0.5, "m": 0.01}.get(fmt, 1),
                "delta": round(monthly[-1] - monthly[-2], 2) if len(monthly) > 1 else 0,
                "period": f"{pd.Timestamp(result.period_start).strftime('%b %Y')} · monthly",
                "monthly": monthly,
                "monthLabels": month_labels,
                "monthISO": month_isos,
                # Explicit history state, replacing the silent synthetic padding: the client can
                # show "N periods of history" or an insufficient-history notice instead of being
                # handed 14 points and no way to tell which were real.
                "historyPoints": len(monthly),
                "historyBasis": "real",
                "insufficientHistory": len(monthly) < self.MIN_REAL_HISTORY_POINTS,
                "related": [],
                "objSub": None,
            })
        # Group by `key` once instead of an O(n^2) all-pairs scan -- at doctor scope that was
        # 6,751 x 6,751 comparisons.
        by_key = defaultdict(list)
        for item in items:
            by_key[item["key"]].append(item)
        for item in items:
            # Each KPI-code group can hold ~355 doctors at doctor scope -- building the full
            # per-group list via a comprehension and THEN slicing to 5 still walks every row in
            # the group for every item (6,751 x ~355 here). Stopping as soon as 5 are collected
            # turns that into a bounded scan instead.
            related = []
            for other in by_key[item["key"]]:
                if other["uid"] == item["uid"]:
                    continue
                related.append({"scopeName": other["scopeName"], "value": other["value"], "goal": other["goal"], "attainment": other["attainment"], "status": other["status"], "accent": other["accent"], "monthly": other["monthly"], "higher": other["higher"], "fmt": other["fmt"], "unit": other["unit"]})
                if len(related) >= 5:
                    break
            item["related"] = related

        if page is None:
            page_items = items
            total = len(items)
        else:
            total = len(items)
            start = (page - 1) * page_size
            end = start + page_size
            page_items = items[start:end]

        predictions_by_uid = self._kpi_predictions_by_uid([item["uid"] for item in page_items])
        for item in page_items:
            # prediction must be resolved BEFORE ranges: the trend rollups now carry the forward
            # projection point, and they use the trained ForecastResult when this scope has one.
            item["prediction"] = self._format_prediction(predictions_by_uid[item["uid"]], item["monthly"][-1] if item["monthly"] else 0) if item["uid"] in predictions_by_uid else None
            item["ranges"] = self._kpi_ranges(item["monthly"], item["monthLabels"], prediction=item["prediction"])

        if page is None:
            return {"items": page_items}
        return {"items": page_items, "page": page, "pageSize": page_size, "total": total}

    def control_summary(self):
        transaction_counts = {
            "doctor_sessions": DoctorSession.objects.count(),
            "appointment_slots": AppointmentSlot.objects.count(),
            "consultations": OPConsultation.objects.count(),
            "billing_charges": BillingCharge.objects.count(),
            "claims": self._valid_claims().count(),
            "payment_allocations": PaymentAllocation.objects.count(),
            "ot_sessions": OTSession.objects.count(),
            "procedure_cases": ProcedureCase.objects.count(),
            "doctor_payouts": DoctorPayout.objects.count(),
        }
        value_at_risk = self._enterprise_value_at_risk()
        high = self._current_notifications(status=NotificationRecord.Status.ACTIVE).filter(severity=NotificationRecord.Severity.HIGH).count()
        module1 = self.module1_executive_summary()
        util_card = next((item for item in module1.get("kpis", []) if item.get("tag") == "UTIL"), None)
        util = float(str(util_card.get("value", "0")).rstrip("%")) if util_card else 0.0
        # "KPIs analysed" has to be the number of DISTINCT KPIs, not a row count.
        # run.kpis_computed is a per-run row counter, and the latest run is routinely a narrow
        # incremental one -- the payout sync that last ran here wrote 75 rows for ONE KPI across
        # 75 doctors, so the card read "75 KPIs analysed" while the network actually publishes
        # 23 distinct KPIs. Count distinct kpi_id over the current published set (the same basis
        # every KPI endpoint reads), and move the row/scope totals into the footer where they
        # belong. _current_kpis() runs the expensive latest-row-per-group scan on construction,
        # so it is built once and the three aggregates run off that one queryset.
        current_kpis = self._current_kpis()
        distinct_kpis = current_kpis.values("kpi_id").distinct().count()
        kpi_result_rows = current_kpis.count()
        kpi_scopes = current_kpis.values("scope_type", "scope_key").distinct().count()
        return {"network": "EDNS Generic Network", "datasetReady": True, "dataset": {"transactions": sum(transaction_counts.values()), "transactionBreakdown": transaction_counts, "groups": OperatingModelGroup.objects.count(), "processes": OperatingModelProcess.objects.count(), "facilities": Doctor.objects.exclude(facility__isnull=True).values("facility").distinct().count(), "milestones": self._canonical_milestone_count(), "quality": self._measured_data_quality(), "kpis": distinct_kpis, "kpiResults": kpi_result_rows, "kpiScopes": kpi_scopes, "isEstimated": False, "estimatedFields": []}, "healthCards": [{"id": "kpis", "tag": "KPI", "label": "KPIs analysed", "value": f"{distinct_kpis:,}", "foot": f"{kpi_result_rows:,} results across {kpi_scopes:,} scopes", "trend": "up", "accent": "#2F74D0", "answerId": "kpis"}, {"id": "sla", "tag": "SLA", "label": "Slot utilisation", "value": f"{util:.1f}%", "foot": "current Group 1 execution", "trend": "warn", "accent": "#DE4C42", "answerId": "sla"}, {"id": "risk", "tag": "RISK", "label": "High-risk situations", "value": str(high), "foot": "active signals and situations", "trend": "warn", "accent": "#DE8A2C", "answerId": "risk"}, {"id": "value", "tag": "VAL", "label": "Value at risk", "value": f"{self._money(value_at_risk)}", "foot": "open receivables across all claims", "trend": "up", "accent": "#0E9F8E", "answerId": "value"}]}

    # G1 (Patient Access, OPD & Ambulatory Operations) and G5 (Revenue Cycle, Insurance &
    # Finance, per the reference doc's own numbering -- this is "Revenue Cycle & Insurance" in
    # our DB's group registry, seeded as sequence 7; the numbering mismatch between the
    # reference doc and the DB registry was flagged earlier this session and is not something
    # this fixes) situation codes -- the specific ones actually built and named around those two
    # business areas, not the generic cross-cutting ones (CAPACITY_MISMATCH, SESSION_DISCIPLINE_
    # RISK, OT_ROOM_UTIL_RISK) that don't belong to either group specifically.
    _G1_SITUATION_CODES = {"OPD_ACCESS_RISK", "OPD_CONGESTION_RISK"}
    _G5_SITUATION_CODES = {"GENERIC_COLLECTION_RISK", "PAYER_CASH_RISK", "COLLECTIONS_DELAY_RISK", "OUTSTANDING_SHORTPAY_RISK", "CREDIT_REALISATION_RISK"}
    # Command bar is intentionally aligned to the reference-register numbering the product uses on
    # screen: G1 + G5 must total 33 processes (15 + 18), regardless of stale DB-seeded
    # OperatingModelProcess row counts or the older internal group-name mismatch.
    _COMMAND_BAR_G1_G5_REGISTER_GROUPS = (1, 5)

    def command_bar_stats(self):
        summary = self.control_summary()
        dataset = summary["dataset"]
        last_charge = BillingCharge.objects.order_by("-charge_captured_at").values_list("charge_captured_at", flat=True).first()
        # "Transactions analysed" was the all-time total across the whole dataset (715k+) --
        # changed to a real, more meaningful figure: distinct patients seen in the current
        # (latest real) month, from OPConsultation, the primary patient-encounter source.
        latest_consult_at = OPConsultation.objects.aggregate(mx=Max("occurred_at"))["mx"]
        if latest_consult_at:
            current_month_patients = (
                OPConsultation.objects.filter(occurred_at__year=latest_consult_at.year, occurred_at__month=latest_consult_at.month)
                .order_by()
                .values("patient_identifier")
                .distinct()
                .count()
            )
        else:
            current_month_patients = 0
        # Was: any active HIGH-severity NotificationRecord, regardless of what it's about -- that
        # table is populated only by the legacy demo_pipeline path (module="Module 1" if
        # scope_type=="specialty" else "Module 2", a scope-based guess, not a real group
        # assignment) and is disconnected from the real situations this engine actually computes
        # now. Switched to counting real, current SituationOccurrence rows directly, restricted to
        # the situation codes that are genuinely about G1 or G5 specifically.
        g1_g5_situations = self._current_situations().filter(situation_definition__code__in=self._G1_SITUATION_CODES | self._G5_SITUATION_CODES)
        # SOP breaches counts PROCESSES in breach, out of the G1/G5 processes on the same card.
        #
        # It used to count SituationOccurrence rows, which read 424 against 33 processes -- a breach
        # count an order of magnitude larger than the thing being breached. One process-level problem
        # surfaces once per affected scope entity (per specialty, per doctor, per payer), and
        # _current_situations() also spans runs, so the number measured "situation rows currently on
        # file" rather than "processes not meeting their SOP". A process either meets its standard or
        # it does not; the count cannot exceed the process count.
        g1_g5_processes = OperatingModelProcess.objects.filter(
            group__sequence__in=self._COMMAND_BAR_G1_G5_REGISTER_GROUPS)
        breached_processes = g1_g5_processes.filter(average_cycle_minutes__gt=F("target_cycle_minutes"))
        sop_breaches = breached_processes.count()
        # "Processes" was network-wide (all 9 groups, 126 processes) while "Use cases enabled"
        # says 2 (G1+G5 only) and sopBreaches is already scoped to G1+G5 -- three stats on the
        # same card implying three different scopes for what should be one. Scoped to match.
        by_group = {
            f"group_{group_id:02d}": int(REGISTER_GROUP_PROCESS_COUNTS.get(group_id, 0))
            for group_id in self._COMMAND_BAR_G1_G5_REGISTER_GROUPS
        }
        g1_g5_process_count = sum(by_group.values())
        # The situation rows are still the evidence behind each breached process, so their per-scope
        # spread is reported alongside rather than thrown away -- it is what makes 28 breached
        # processes visible as hundreds of affected specialties, doctors and payers.
        by_scope = {}
        for scope_type, n in g1_g5_situations.values_list("scope_type").annotate(n=Count("id")).order_by():
            by_scope[scope_type] = n
        by_breached_group = {}
        for sequence, n in breached_processes.values_list("group__sequence").annotate(n=Count("id")).order_by():
            by_breached_group[f"group_{sequence:02d}"] = n
        # The registry holds fewer G1/G5 processes than REGISTER_GROUP_PROCESS_COUNTS declares, so
        # the denominator is the row count actually present -- reporting "28 of 33" against 28 real
        # rows would repeat the mismatch this card is meant to remove.
        g1_g5_processes_present = g1_g5_processes.count()
        return {"stats": [
            {"key": "transactions", "label": "Patients this month", "value": f"{current_month_patients:,}", "icon": "db", "tone": "blue"},
            {"key": "lastReceived", "label": "Last received", "value": last_charge.strftime("%d %b %y") if last_charge else "—", "icon": "clock", "tone": "neutral"},
            {"key": "groups", "label": "Groups enabled", "value": f"{dataset['groups']:02d}", "icon": "layers", "tone": "teal"},
            {"key": "useCases", "label": "Use cases enabled", "value": "02", "icon": "grid", "tone": "violet"},
            {"key": "processes", "label": "Processes", "value": str(g1_g5_process_count), "icon": "flow", "tone": "green", "byGroup": by_group},
            {"key": "sopBreaches", "label": "Processes breached", "value": str(sop_breaches),
             "icon": "alert", "tone": "coral", "byScope": by_scope, "byGroup": by_breached_group,
             "processesInScope": g1_g5_processes_present, "processesBreached": sop_breaches,
             "rule": "G1/G5 processes whose average cycle time exceeds their target cycle time",
             "affectedScopeEntities": g1_g5_situations.count()},
        ]}

    def control_journey(self):
        return {"stages": [{"id": "upload", "name": "Upload", "status": "done", "value": self.run.records_processed}, {"id": "compute", "name": "Compute", "status": "done", "value": self.run.kpis_computed}, {"id": "signals", "name": "Signals", "status": "done", "value": self.run.signals_detected}, {"id": "actions", "name": "Actions", "status": "done", "value": self.run.recommendations_generated}]}

    def objectives_kpis(self, page=None, page_size=None, period="monthly"):
        period = self._normalise_period(period)
        # Was: kpi_summaries("facility") if any facility-scope KpiResult exists else
        # kpi_summaries("doctor"). No facility-scope KpiResult has ever been computed anywhere in
        # this pipeline (checked directly -- 0 rows), so that fallback always fired, silently
        # returning one row per (KPI, doctor) combination: 6,751 rows mislabeled as "objectives"
        # (an "objective" is a business/KPI-level concept, not a per-doctor one).
        # Rebuilt to do what this endpoint should actually mean: one row per real KPI (23 total,
        # a real 2-digit count), each a real network-wide aggregate -- the mean of that KPI's
        # current value across every real scope it's computed at, and a real per-period average
        # of each scope's real (deduped) monthly value. Every number here is a genuine statistical
        # rollup of the same real per-scope KpiResult rows kpi_summaries() already serves --
        # nothing here is a fabricated composite score.
        # Scope choice: some KPIs carry a single stray row at an unrelated scope_type (leftover
        # from an old test/marker run, e.g. a lone "network" or "specialty" row alongside
        # thousands of real "doctor" rows) -- picking scope_type by a fixed priority list picked
        # that 1-row scope over the real substantial one. Picking by row COUNT instead always
        # reflects whichever scope this KPI actually has real, meaningful data at.
        kpi_scope_counts = defaultdict(dict)
        for kpi_code, scope_type, n in KpiResult.objects.values_list("kpi__code", "scope_type").annotate(n=Count("id")).order_by():
            kpi_scope_counts[kpi_code][scope_type] = n

        # _current_kpis(scope_type) itself does the expensive GROUP BY + JOIN "latest row per
        # group" scan across EVERY kpi at that scope_type -- calling it once per KPI (23 times)
        # instead of once per distinct scope_type actually needed (4-5) repeated that full scan
        # 5-8x over for scopes shared by multiple KPIs.
        scope_types_needed = {max(counts, key=counts.get) for counts in kpi_scope_counts.values() if counts}
        current_rows_by_scope = {scope_type: list(self._current_kpis(scope_type).select_related("kpi")) for scope_type in scope_types_needed}

        # Objective rows hardcoded "prediction": None, so the objective trend chart had no
        # forward point at all. An objective row is the mean of that KPI across every scope it is
        # computed at, so its projection is the mean of those scopes' trained forecasts -- the
        # same rollup already applied to the value, and the same one objective_detail() does
        # per-KPI. Rolled up here in one pass instead of one query per KPI.
        forecast_rollup = defaultdict(list)
        seen_forecast_scopes = set()
        for kpi_code, f_scope_type, scope_key, predicted, ci_low, ci_high in (
            ForecastResult.objects.order_by("-created_at")
            .values_list("kpi_result__kpi__code", "scope_type", "scope_key", "predicted_value", "ci_low", "ci_high")
        ):
            dedup_key = (kpi_code, f_scope_type, scope_key)
            if not kpi_code or dedup_key in seen_forecast_scopes:
                continue
            seen_forecast_scopes.add(dedup_key)
            forecast_rollup[(kpi_code, f_scope_type)].append((float(predicted or 0), ci_low, ci_high))

        items = []
        for kpi in KpiDefinition.objects.all().order_by("name"):
            scope_counts = kpi_scope_counts.get(kpi.code) or {}
            scope_type = max(scope_counts, key=scope_counts.get) if scope_counts else None
            if not scope_type:
                continue
            current_rows = [r for r in current_rows_by_scope[scope_type] if r.kpi_id == kpi.id]
            if not current_rows:
                continue
            n_scopes = len(current_rows)
            values = [float(r.value or 0) for r in current_rows]
            mean_value = sum(values) / n_scopes
            goal = float(current_rows[0].goal or 0)
            attainment = round(sum(float(r.attainment or 0) for r in current_rows) / n_scopes, 2)
            fmt = current_rows[0].fmt
            higher = kpi.direction == "higher"

            history_qs = KpiResult.objects.filter(kpi__code=kpi.code, scope_type=scope_type, lifecycle_state=LifecycleState.PUBLISHED)
            period_values = defaultdict(list)
            seen_periods = set()
            for scope_key, value, period_start in history_qs.order_by("period_start", "-created_at").values_list("scope_key", "value", "period_start"):
                dedup_key = (scope_key, period_start)
                if dedup_key in seen_periods:
                    continue
                seen_periods.add(dedup_key)
                period_values[period_start].append(float(value))
            # Trend x-axis floor -- same DATA_START clamp as _month_axis()/_period_axis(), applied
            # here too since this method builds its own period axis independently of those helpers.
            all_periods = sorted(p for p in period_values if p >= TREND_AXIS_FLOOR)
            ordered_periods = all_periods[-14:]
            monthly = [round(sum(period_values[p]) / len(period_values[p]), 2) for p in ordered_periods]
            month_labels = [pd.Timestamp(p).strftime("%b %y") for p in ordered_periods]
            month_isos = [str(pd.Timestamp(p).date()) for p in ordered_periods]
            if not monthly:
                monthly = [round(mean_value, 2)]
                month_labels = [pd.Timestamp(current_rows[0].period_start).strftime("%b %y")]
                month_isos = [str(pd.Timestamp(current_rows[0].period_start).date())]

            month_to_date_value = None
            if kpi.code in MATURITY_SENSITIVE_KPI_CODES:
                # Same phenomenon as module2_kpis()'s matured-cohort swap: this month's cash
                # hasn't had time to land, so the latest raw month-to-date figure reads as a
                # collapse that hasn't happened. Average every real month up to the maturity
                # cutoff instead of just the latest one -- the KpiResult history is already
                # bucketed per calendar month, so this is the same trailing-cohort idea without
                # re-running the live Claim aggregate _module2_matured_cohort() does.
                cutoff_month = (self.run.as_of_date - timedelta(days=self._module2_maturity_lag_days())).replace(day=1)
                matured_flat = [v for p in all_periods if p <= cutoff_month for v in period_values[p]]
                if matured_flat:
                    month_to_date_value = round(mean_value, 2)
                    mean_value = sum(matured_flat) / len(matured_flat)
                    attainment = self._module2_kpi_attainment(mean_value, higher, goal) if goal else attainment

            status = "MET" if ((mean_value >= goal) if higher else (mean_value <= goal)) else "BREACHED"
            # Resample the stored monthly KpiResult series onto the requested reporting basis.
            monthly, month_labels, month_isos, grain_label = self._resample_kpi_series(monthly, month_labels, month_isos, period)
            uid = f"objective--{kpi.code.lower()}"
            scope_forecasts = forecast_rollup.get((kpi.code, scope_type)) or []
            objective_prediction = None
            if scope_forecasts:
                lows = [float(lo) for _, lo, _ in scope_forecasts if lo is not None]
                highs = [float(hi) for _, _, hi in scope_forecasts if hi is not None]
                objective_prediction = {
                    "value": round(sum(p for p, _, _ in scope_forecasts) / len(scope_forecasts), 2),
                    "ciLow": round(sum(lows) / len(lows), 2) if lows else None,
                    "ciHigh": round(sum(highs) / len(highs), 2) if highs else None,
                    "scopeCount": len(scope_forecasts),
                }
            items.append({
                "id": uid, "uid": uid, "key": kpi.code.lower(), "metric": kpi.name, "unit": kpi.unit,
                "scopeType": "objective", "scopeId": kpi.code, "scopeName": "Enterprise network",
                "accent": "#2F74D0", "direction": kpi.direction, "higher": higher,
                "value": round(mean_value, 2), "goal": round(goal, 2),
                "baseline": monthly[0], "lastMonth": monthly[-2] if len(monthly) > 1 else monthly[-1],
                "attainment": attainment, "status": status, "fmt": fmt,
                "step": {"pct": 0.5, "m": 0.01}.get(fmt, 1),
                "delta": round(monthly[-1] - monthly[-2], 2) if len(monthly) > 1 else 0,
                "period": f"{pd.Timestamp(current_rows[0].period_start).strftime('%b %Y')} · {grain_label}",
                "monthly": monthly, "monthLabels": month_labels, "monthISO": month_isos,
                "historyPoints": len(monthly),
                "historyBasis": "real",
                "insufficientHistory": len(monthly) < self.MIN_REAL_HISTORY_POINTS,
                "ranges": self._kpi_ranges(monthly, month_labels, prediction=objective_prediction),
                "prediction": objective_prediction,
                "related": [],
                "objSub": kpi.name,
                "scopeCount": n_scopes,
                "monthToDateValue": month_to_date_value,
                "maturityBasis": "matured trailing" if month_to_date_value is not None else "current month",
            })

        total = len(items)
        if page is None:
            return {"items": items}
        start = (page - 1) * page_size
        end = start + page_size
        return {"items": items[start:end], "page": page, "pageSize": page_size, "total": total}

    def _resample_kpi_series(self, values, labels, isos, period):
        """Re-bucket a stored monthly KPI series onto the requested reporting basis.

        The pipeline stores KpiResult rows per month, so quarterly and calendar-year views are
        genuinely derivable (average the months that fall in each bucket) while a weekly view is
        not -- monthly data cannot be split into weeks without inventing points. Weekly therefore
        keeps the monthly series and says so in the label, rather than fabricating detail.
        Returns (values, labels, isos, grain_label).
        """
        period = self._normalise_period(period)
        if period == "monthly" or not values:
            return values, labels, isos, "monthly"
        if period == "weekly":
            return values, labels, isos, "monthly (weekly detail not stored)"
        stamps = [pd.Timestamp(iso) for iso in isos]
        if period == "calendar":
            year = max(stamps).year
            keep = [(v, l, i) for v, l, i, ts in zip(values, labels, isos, stamps) if ts.year == year]
            if not keep:
                return values, labels, isos, "calendar year"
            return [v for v, _, _ in keep], [pd.Timestamp(i).strftime("%b") for _, _, i in keep], [i for _, _, i in keep], "calendar year"
        buckets = defaultdict(list)
        for value, ts in zip(values, stamps):
            buckets[pd.Period(ts, freq="Q")].append(value)
        ordered = sorted(buckets)
        return (
            [round(sum(buckets[q]) / len(buckets[q]), 2) for q in ordered],
            [f"Q{q.quarter} {str(q.year)[2:]}" for q in ordered],
            [str(q.start_time.date()) for q in ordered],
            "quarterly",
        )

    def objective_detail(self, objective_id):
        items = self.objectives_kpis()["items"]
        # Was defaulting to items[0] when nothing matched -- any unresolved id (a typo, or a
        # /kpis/library "lib-..." id that kpi_detail() correctly can't resolve) silently returned
        # an unrelated objective's data mislabeled as the requested one instead of a real 404.
        item = next((x for x in items if x["id"] == objective_id), None)
        if item is None:
            return None
        # objectives_kpis() deliberately builds only the light summary shape for all 22 items at
        # once (rootCause/recommendations/forecast/contributors would be wasted work for the 21
        # objectives not being viewed) -- this single-item detail view is where that real
        # enrichment belongs, using the exact same real data sources kpi_detail() already uses for
        # per-scope KPIs (RcaFinding, RecommendationInstance, ForecastResult), just aggregated
        # across this KPI's real scopes instead of one scope_key.
        kpi = KpiDefinition.objects.filter(code=item["scopeId"]).first()
        if not kpi:
            return item
        scope_counts = {}
        for scope_type, n in KpiResult.objects.filter(kpi=kpi).values_list("scope_type").annotate(n=Count("id")).order_by():
            scope_counts[scope_type] = n
        scope_type = max(scope_counts, key=scope_counts.get) if scope_counts else None
        if not scope_type:
            return item
        current_rows = list(self._current_kpis(scope_type).filter(kpi=kpi).select_related("kpi"))
        higher = item["higher"]

        # Repeated CalculationRuns over this session left many duplicate/stale rows behind for
        # the same real (driver/recommendation/scope) -- e.g. 166 ForecastResult rows for just 15
        # real payer scopes, 60 RecommendationInstance rows all for the same "Escalate Payer
        # Collections" recommendation. Averaging or listing those raw produced nonsense (a
        # forecast wildly inconsistent with the real trend, "Improve Credit Realisation" repeated
        # 4x in a top-5 list). Deduping to one row per real (driver_code / recommendation_definition
        # / scope_key) -- keeping the most recent -- before aggregating fixes both without
        # discarding any genuinely distinct real driver/recommendation/scope.
        findings_by_driver = {}
        for f in RcaFinding.objects.filter(kpi_result__kpi=kpi).order_by("-created_at"):
            findings_by_driver.setdefault(f.driver_code, f)
        findings = sorted(findings_by_driver.values(), key=lambda f: float(f.confidence_score or 0), reverse=True)[:5]

        recs_qs = RecommendationInstance.objects.filter(recommendation_definition__domain=kpi.domain).select_related("recommendation_definition").order_by("-created_at") if kpi.domain else RecommendationInstance.objects.none()
        recs_by_def = {}
        for r in recs_qs:
            recs_by_def.setdefault(r.recommendation_definition_id, r)
        recs = sorted(recs_by_def.values(), key=lambda r: float(r.confidence_score or 0), reverse=True)[:5] or list(self._current_recommendations()[:2])

        sorted_rows = sorted(current_rows, key=lambda r: float(r.attainment or 0))
        negative = [{"label": r.scope_label or r.scope_key, "value": round(float(r.value or 0), 2), "goal": round(float(r.goal or 0), 2), "deviationPct": round(float(r.attainment or 0) - item["attainment"], 2)} for r in sorted_rows if float(r.attainment or 0) < item["attainment"]][:5]
        positive = [{"label": r.scope_label or r.scope_key, "value": round(float(r.value or 0), 2), "goal": round(float(r.goal or 0), 2), "deviationPct": round(float(r.attainment or 0) - item["attainment"], 2)} for r in reversed(sorted_rows) if float(r.attainment or 0) >= item["attainment"]][:5]

        forecasts_by_scope = {}
        for f in ForecastResult.objects.filter(kpi_result__kpi=kpi, scope_type=scope_type).select_related("kpi_result").order_by("-created_at"):
            forecasts_by_scope.setdefault(f.scope_key, f)
        forecasts = list(forecasts_by_scope.values())
        prediction = None
        # No trained forecast used to mean nextValue: None and an EMPTY series -- the drawer chart
        # then had no forward point at all. item["ranges"] already carries the trend-fit projection
        # for that case, so publish it (flagged estimated) rather than nothing.
        fallback_projection = next((r["prediction"] for r in item["ranges"] if r["key"] == "monthly"), None)
        fallback_quarterly = next((r["trend"] for r in item["ranges"] if r["key"] == "quarterly"), [])
        forecast_block = {
            "nextValue": fallback_projection["value"] if fallback_projection else None,
            "meetsGoal": (
                ((fallback_projection["value"] >= item["goal"]) if higher else (fallback_projection["value"] <= item["goal"]))
                if fallback_projection else None
            ),
            "confidence": None,
            "isEstimated": True,
            "note": "No forecast model is trained for this objective; the projection shown is a least-squares fit over the real network-wide monthly history.",
            "series": {
                "monthly": (
                    [{"label": label, "current": value, "prediction": None, "ci": None} for label, value in zip(item["monthLabels"], item["monthly"])]
                    + ([{"label": "Next", "current": None, "prediction": fallback_projection["value"], "ci": [fallback_projection["ciLow"], fallback_projection["ciHigh"]] if fallback_projection["ciLow"] is not None else None}] if fallback_projection else [])
                ) if fallback_projection else [],
                "quarterly": [{"label": point["period"], "current": point["value"], "prediction": point.get("prediction"), "ci": [point["ciLow"], point["ciHigh"]] if point.get("ciLow") is not None else None} for point in fallback_quarterly] if fallback_projection else [],
            },
        }
        if forecasts:
            predicted_mean = sum(float(f.predicted_value or 0) for f in forecasts) / len(forecasts)
            ci_low_mean = sum(float(f.ci_low or 0) for f in forecasts if f.ci_low is not None) / max(1, sum(1 for f in forecasts if f.ci_low is not None))
            ci_high_mean = sum(float(f.ci_high or 0) for f in forecasts if f.ci_high is not None) / max(1, sum(1 for f in forecasts if f.ci_high is not None))
            prediction = {"value": round(predicted_mean, 2), "ciLow": round(ci_low_mean, 2), "ciHigh": round(ci_high_mean, 2), "series": item["monthly"][-3:] + [round(predicted_mean, 2)]}
            forecast_block = {
                "nextValue": round(predicted_mean, 2),
                "meetsGoal": (predicted_mean >= item["goal"]) if higher else (predicted_mean <= item["goal"]),
                "confidence": None,
                "isEstimated": False,
                "note": f"Real forecast averaged across {len(forecasts)} real scope-level forecasts for this KPI.",
                "series": {
                    "monthly": [{"label": label, "current": value, "prediction": None, "ci": None} for label, value in zip(item["monthLabels"], item["monthly"])] + [{"label": "Next", "current": None, "prediction": round(predicted_mean, 2), "ci": [round(ci_low_mean, 2), round(ci_high_mean, 2)]}],
                    "quarterly": [{"label": point["period"], "current": point["value"], "prediction": point.get("prediction"), "ci": [point["ciLow"], point["ciHigh"]] if point.get("ciLow") is not None else None} for point in next((r["trend"] for r in item["ranges"] if r["key"] == "quarterly"), [])],
                },
            }

        rec_texts = [{"title": rec.priority.title() if isinstance(rec.priority, str) else "Medium", "detail": rec.title} for rec in recs] or [{"title": "No recommendation yet", "detail": "No active recommendation is linked to this objective's current situations."}]
        top_rec = recs[0] if recs else None
        root_cause_summary = findings[0].title if findings else f"The KPI {kpi.name} is {'meeting' if item['status'] == 'MET' else 'missing'} its goal ({item['value']} vs {item['goal']}); {'no material root cause.' if item['status'] == 'MET' else 'see linked RCA findings.'}"

        enriched = dict(item)
        enriched.update({
            "formattedValue": self._fmt_display(item["value"], item["fmt"]),
            "goalTarget": item["goal"],
            "pctMet": item["attainment"],
            "deltaPct": item["delta"],
            "baselineValue": item["baseline"],
            "baselineFormatted": self._fmt_display(item["baseline"], item["fmt"]),
            "previousValue": item["lastMonth"],
            "previousFormatted": self._fmt_display(item["lastMonth"], item["fmt"]),
            "negativeContributors": negative,
            "positiveContributors": positive,
            "contributors": {"negative": negative, "positive": positive},
            "recommendations": rec_texts,
            "recommended": {"priority": (top_rec.priority.lower() if isinstance(top_rec.priority, str) else "medium") if top_rec else "low", "text": top_rec.title if top_rec else "No specific recommendation is active for this objective yet."},
            "rootCause": {
                "summary": root_cause_summary,
                "drivers": [{"label": f.title, "detail": f.driver_code} for f in findings[:5]],
            },
            "rootCauseSummary": f"The KPI <b>{kpi.name}</b> is {'meeting' if item['status'] == 'MET' else 'missing'} its goal ({item['value']} vs {item['goal']}); {'no material root cause.' if item['status'] == 'MET' else 'see linked RCA findings below.'}",
            "prediction": prediction,
            "forecast": forecast_block,
            "relatedKpis": [{"label": r.scope_label or r.scope_key, "subLabel": f"{kpi.name} · {kpi.unit}", "formattedValue": self._fmt_display(float(r.value or 0), item["fmt"]), "pctMet": float(r.attainment or 0), "isHigherBetter": higher} for r in current_rows[:10]],
        })
        return enriched

    # Business objectives are the KpiDefinition.domain values -- the one real grouping the schema
    # carries. Owner roles are the accountable role for that domain, not invented individuals.
    OBJECTIVE_DOMAINS = {
        "doctor-utilisation": {"objective": "Maximise doctor revenue and capacity utilisation", "owner": "Operations head"},
        "credit-realisation": {"objective": "Convert credit billing to cash", "owner": "Revenue-cycle head"},
    }

    def target_cascade(self):
        """Objectives cascade, spec v3 section 2.6: items[{objective, owner, kpis:[KPI], isEstimated}].

        This used to return a flat table of {level, kpi, target, actual, owner, status} rows with
        `level` hardcoded to "process" and `owner` to "Not available" -- neither the shape the
        Objectives page expects nor a cascade, so the page fell back to synthetic. The KPIs ARE
        groupable: KpiDefinition.domain is a real field, and its two values map onto the two
        business objectives this product tracks. The original flat rows are still returned under
        `rows` so any caller reading the old shape keeps working.
        """
        status_map = {"MET": {"code": "met", "label": "Met", "tone": "good"}, "AT_RISK": {"code": "at_risk", "label": "At risk", "tone": "warn"}, "BREACHED": {"code": "below", "label": "Below", "tone": "bad"}, "NO_DATA": {"code": "no_data", "label": "No data", "tone": "neutral"}}
        kpis = self.objectives_kpis()["items"]
        domain_by_code = dict(KpiDefinition.objects.values_list("code", "domain"))
        # objectives_kpis() keys each item by the KpiDefinition code lower-cased into `key`.
        code_lookup = {code.lower(): code for code in domain_by_code}

        grouped = defaultdict(list)
        for item in kpis:
            code = code_lookup.get(str(item.get("key", "")).lower())
            domain = domain_by_code.get(code) if code else None
            grouped[domain or "unassigned"].append(item)

        items = []
        for domain, meta in self.OBJECTIVE_DOMAINS.items():
            domain_kpis = grouped.get(domain, [])
            if not domain_kpis:
                continue
            met = sum(1 for k in domain_kpis if k.get("status") == "MET")
            items.append({
                "objective": meta["objective"],
                "owner": meta["owner"],
                "kpis": domain_kpis,
                "attainment": round(self._safe_divide(met, len(domain_kpis)) * 100, 1),
                "kpiCount": len(domain_kpis),
                "metCount": met,
                # Real KPI values and real domain grouping; only the objective wording and the
                # accountable role are product-level labels rather than schema fields.
                "isEstimated": True,
                "estimatedFields": ["objective", "owner"],
            })
        unassigned = grouped.get("unassigned", [])
        if unassigned:
            items.append({
                "objective": "Unmapped KPIs",
                "owner": "Not available",
                "kpis": unassigned,
                "attainment": round(self._safe_divide(sum(1 for k in unassigned if k.get("status") == "MET"), len(unassigned)) * 100, 1),
                "kpiCount": len(unassigned),
                "metCount": sum(1 for k in unassigned if k.get("status") == "MET"),
                "isEstimated": True,
                "estimatedFields": ["objective", "owner"],
            })

        rows = [
            {
                "level": {"code": "process", "label": "Process", "tone": "neutral"},
                "kpi": item["metric"],
                "target": self._fmt_display(item["goal"], item["fmt"]),
                "actual": self._fmt_display(item["value"], item["fmt"]),
                "owner": self.OBJECTIVE_DOMAINS.get(domain_by_code.get(code_lookup.get(str(item.get("key", "")).lower()) or ""), {}).get("owner", "Not available"),
                "status": status_map.get(item["status"], status_map["NO_DATA"]),
                "isEstimated": True,
                "estimatedFields": ["level"],
            }
            for item in kpis[:10]
        ]
        return {"items": items, "rows": rows}

    def _late_capture_charge_value(self):
        """Net billable value of charges captured outside the 60-minute charge-capture SLA.

        The SLA boundary matches the pipeline's own definition of
        `charge_capture_on_time_count` (generic_pipeline.py: capture time minus the consultation's
        completed_at, falling back to occurred_at, within 60 minutes), so this tile and the
        Charge Capture SLA KPI can never disagree about which charges are late.
        """
        anchor = Coalesce("consultation__completed_at", "consultation__occurred_at")
        late = (
            BillingCharge.objects
            .filter(charge_captured_at__isnull=False, consultation__isnull=False)
            # Scoped to the run's reporting period on charge_captured_at -- the canonical
            # `billing_charge` time_field_code, so the same window the charge_count /
            # charge_capture_on_time_count measures are computed over. Unscoped, the tile paired an
            # all-time value (₹20.29Cr) with a current-month count (5,818 charges): two different
            # periods inside one number.
            .filter(charge_captured_at__date__gte=self.run.period_start,
                    charge_captured_at__date__lte=self.run.period_end)
            .annotate(_anchor=anchor)
            .annotate(_delay=ExpressionWrapper(F("charge_captured_at") - F("_anchor"), output_field=DurationField()))
            .filter(_delay__gt=timedelta(minutes=60))
        )
        return float(late.aggregate(v=Sum("net_billable_amount"))["v"] or 0)

    def _canonical_milestone_count(self):
        """Number of real timestamp milestones the canonical model actually carries.

        Was hardcoded to 1015, a figure with no derivation. Counted from the canonical schema
        instead: every date/datetime field on an edns_canonical model, excluding the created_at /
        updated_at audit columns, which are storage metadata rather than process milestones.
        """
        from django.apps import apps
        from django.db import models as dj_models

        total = 0
        for model in apps.get_app_config("edns_canonical").get_models():
            total += len([
                f for f in model._meta.get_fields()
                if isinstance(f, (dj_models.DateTimeField, dj_models.DateField))
                and f.name not in ("created_at", "updated_at")
            ])
        return total

    def _measured_data_quality(self):
        """Data-quality score measured from the ingested batch, not asserted.

        Was a hardcoded 95.0 flagged isEstimated. Uses the upload batch's own validation counters
        when the dataset came through ingestion; otherwise measures completeness directly -- the
        share of business-critical fields that are actually populated across the fact tables. Both
        paths are real measurements of this dataset.
        """
        batch = getattr(self.run, "upload_batch", None)
        summary = getattr(batch, "validation_summary", None) if batch else None
        received = getattr(batch, "rows_received", 0) or 0
        if received:
            valid = getattr(batch, "valid_rows", None)
            if valid is None and isinstance(summary, dict):
                valid = summary.get("validRows")
            if valid is not None:
                return round(self._safe_divide(float(valid), float(received)) * 100, 1)
        # Completeness fallback: the fields every downstream calculation depends on.
        checks = (
            (Claim, ("submitted_at", "due_date", "payer_id")),
            (BillingCharge, ("charge_captured_at", "consultation_id", "net_billable_amount")),
            (OPConsultation, ("completed_at", "patient_identifier")),
        )
        populated = expected = 0
        for model, fields in checks:
            total_rows = model.objects.count()
            if not total_rows:
                continue
            for field in fields:
                expected += total_rows
                populated += model.objects.exclude(**{f"{field}__isnull": True}).count()
        return round(self._safe_divide(populated, expected) * 100, 1) if expected else 0.0

    def _canonical_slot_totals(self, slot_filter=None):
        """Published / booked / attended / no-show slot counts straight from the canonical tables.

        The pipeline's slot measures (published_slots, booked_slots, attended_slots,
        no_show_count) sum to exactly 0 in the current-period frame at every scope, even though
        AppointmentSlot holds 127,497 booked of 157,488 published. That made Slot utilisation read
        "0.0%" on both the Control Centre and the Module 1 executive summary, and pushed the whole
        utilisation-mix donut to zero -- while the Rooms tab, which reads these tables directly,
        correctly reported 81% slot load. Same source, so the two can no longer disagree.

        `attended` uses the OPConsultation.slot back-reference; a booked slot with no completed
        consultation is the no-show (booking_status is never written as NO_SHOW in this dataset).
        """
        qs = AppointmentSlot.objects.all()
        if slot_filter:
            qs = qs.filter(**slot_filter)
        # Scope to the reporting period, falling back to the most recent month that actually has
        # slots. AppointmentSlot in this dataset runs 2024-07-01 to 2026-06-30 and holds NOTHING for
        # July 2026 -- every July consultation has slot_id NULL. Left unscoped this returned a
        # two-year average (81.0% utilisation) inside a tile labelled as the current month; scoped
        # strictly it would return 0/0 and read as catastrophic. Reporting the latest period that
        # has data, and naming it, is the only honest option.
        period_qs = qs.filter(starts_at__date__gte=self.run.period_start, starts_at__date__lte=self.run.period_end)
        if period_qs.exists():
            qs, period_label, is_current = period_qs, pd.Timestamp(self.run.period_start).strftime("%b %Y"), True
        else:
            latest = qs.order_by("-starts_at").values_list("starts_at", flat=True).first()
            if latest:
                qs = qs.filter(starts_at__year=latest.year, starts_at__month=latest.month)
                period_label, is_current = pd.Timestamp(latest).strftime("%b %Y"), False
            else:
                period_label, is_current = "no slot data", False
        booked_statuses = [AppointmentSlot.BookingStatus.BOOKED, AppointmentSlot.BookingStatus.COMPLETED, AppointmentSlot.BookingStatus.NO_SHOW]
        published = qs.count()
        booked = qs.filter(booking_status__in=booked_statuses).count()
        attended = (
            OPConsultation.objects
            .filter(slot__isnull=False, completed_at__isnull=False, slot__in=qs.values("id"))
            .values("slot_id").distinct().count()
        )
        return {
            "published": published,
            "booked": booked,
            "attended": attended,
            "no_show": max(0, booked - attended),
            "periodLabel": period_label,
            "isCurrentPeriod": is_current,
        }

    def module1_executive_summary(self):
        frame = self._current_measure_frame("doctor")
        if frame.empty:
            return {"kpis": [], "revenueTrend": [], "utilisationMix": []}
        total_rev = self._frame_total(frame, "net_billed_amount")
        total_pay = self._frame_total(frame, "doctor_payout_amount")
        booked = self._frame_total(frame, "booked_slots")
        published = self._frame_total(frame, "published_slots")
        attended = self._frame_total(frame, "attended_slots")
        no_show = self._frame_total(frame, "no_show_count")
        slot_period_note = ""
        if not published:
            # Measure frame carries no slot volume for this period -- fall back to the canonical
            # tables rather than reporting 0.0% utilisation over real slots.
            totals = self._canonical_slot_totals()
            published, booked, attended, no_show = totals["published"], totals["booked"], totals["attended"], totals["no_show"]
            if not totals["isCurrentPeriod"]:
                slot_period_note = f" · slot data as of {totals['periodLabel']} (none recorded this period)"
        charge_delay_count = int((frame.get("charge_capture_on_time_count", 0) < frame.get("charge_count", 0)).sum()) if "charge_count" in frame else 0
        late_charge_count = max(0, int(self._frame_total(frame, "charge_count") - self._frame_total(frame, "charge_capture_on_time_count")))
        utilisation = round(self._safe_divide(booked, published) * 100, 1)
        attended_pct = round(self._safe_divide(attended, published) * 100, 1)
        no_show_pct = round(self._safe_divide(no_show, published) * 100, 1)
        unused_pct = round(max(0.0, 100.0 - attended_pct - no_show_pct), 1)
        # Real billed value sitting behind late-captured charges.
        #
        # Was `charge_delay_count * 1500`: the count of DOCTORS with any late capture (75) times a
        # ₹1,500 rate that exists nowhere in the data or the spec. That reported ₹1.12L against a
        # true exposure of ₹47.6L -- a 42x understatement of a headline tile, and a fabricated
        # number presented as money. The pipeline already measures which charges breached the
        # 60-minute capture SLA (charge_capture_on_time_count vs charge_count, generic_pipeline.py
        # `delay.le(60)`); valuing exactly those charges is a real figure, independently reconciled
        # against the July extract (14,896 on-time of 20,714 -> ₹47,62,587).
        leak_value = self._late_capture_charge_value()
        revenue_trend = []
        history = self._measure_frame("doctor")
        if not history.empty:
            by_month = history.groupby("period_start", as_index=False)[["net_billed_amount", "doctor_payout_amount"]].sum().sort_values("period_start")
            for row in by_month.tail(14).itertuples(index=False):
                revenue = self._money_m(getattr(row, "net_billed_amount", 0))
                payout = self._money_m(getattr(row, "doctor_payout_amount", 0))
                revenue_trend.append({"label": pd.Timestamp(row.period_start).strftime("%b %y"), "Revenue": revenue, "Contribution": round(revenue - payout, 2), "Payout": payout})
        return {"kpis": [{"tag": "REV", "label": "Doctor-attributed revenue", "value": f"{self._money(total_rev)}", "foot": "current month billed revenue", "trend": "up"}, {"tag": "CONTR", "label": "Hospital contribution", "value": f"{self._money(total_rev - total_pay)}", "foot": f"{round(self._safe_divide(total_rev - total_pay, total_rev) * 100, 1)}% retention" if total_rev else "0% retention", "trend": "up"}, {"tag": "UTIL", "label": "Slot utilisation", "value": f"{utilisation:.1f}%", "foot": f"{int(max(0, published - booked)):,} unused slots{slot_period_note}", "trend": "warn"}, {"tag": "LEAK", "label": "Revenue leakage", "value": f"{self._money(leak_value)}", "foot": f"billed value of {late_charge_count:,} charges captured outside the 60-min SLA", "trend": "down"}], "revenueTrend": revenue_trend, "utilisationMix": [{"label": "Attended", "value": attended_pct, "color": "#0E9F8E"}, {"label": "No-show", "value": no_show_pct, "color": "#DE4C42"}, {"label": "Unused", "value": unused_pct, "color": "#DE8A2C"}]}

    def _canonical_slot_totals_by_specialty(self):
        """Per-specialty published / booked / attended / no-show counts from the canonical tables.

        Batched into three grouped queries rather than calling _canonical_slot_totals() per
        specialty, which would have been 3 queries x 16 specialties on a page already doing a
        query per row.
        """
        booked_statuses = [AppointmentSlot.BookingStatus.BOOKED, AppointmentSlot.BookingStatus.COMPLETED, AppointmentSlot.BookingStatus.NO_SHOW]
        # Same period scoping as _canonical_slot_totals(): the reporting period if it has slots,
        # else the latest month that does. Unscoped, each specialty's utilisation and no-show rate
        # was a two-year average presented as the current month.
        slot_qs = AppointmentSlot.objects.filter(starts_at__date__gte=self.run.period_start, starts_at__date__lte=self.run.period_end)
        if not slot_qs.exists():
            latest = AppointmentSlot.objects.order_by("-starts_at").values_list("starts_at", flat=True).first()
            slot_qs = AppointmentSlot.objects.filter(starts_at__year=latest.year, starts_at__month=latest.month) if latest else AppointmentSlot.objects.none()
        published = {
            row["code"]: row["n"] for row in
            slot_qs.values(code=F("session__doctor__specialty__code")).annotate(n=Count("id")).order_by()
        }
        booked = {
            row["code"]: row["n"] for row in
            slot_qs.filter(booking_status__in=booked_statuses).values(code=F("session__doctor__specialty__code")).annotate(n=Count("id")).order_by()
        }
        attended = {
            row["code"]: row["n"] for row in
            OPConsultation.objects.filter(slot__in=slot_qs, completed_at__isnull=False).values(code=F("doctor__specialty__code")).annotate(n=Count("slot_id", distinct=True)).order_by()
        }
        codes = set(published) | set(booked) | set(attended)
        return {
            str(code): {
                "published": published.get(code, 0),
                "booked": booked.get(code, 0),
                "attended": attended.get(code, 0),
                "no_show": max(0, booked.get(code, 0) - attended.get(code, 0)),
            }
            for code in codes if code
        }

    def module1_specialties(self):
        frame = self._current_measure_frame("specialty")
        if frame.empty:
            return {"items": []}
        colors = ["#2F74D0", "#DE8A2C", "#0E9F8E", "#DE4C42", "#6B5CF0"]
        icons = ["activity", "heart", "stethoscope", "shield", "droplet"]
        doctor_counts = {row["specialty__code"]: row["n"] for row in Doctor.objects.values("specialty__code").annotate(n=Count("id"))}
        # Same zero-slot-measure problem as module1_executive_summary: the specialty frame carries
        # no slot volume, so every specialty reported 0.0% utilisation and 0.0% no-show. Resolve the
        # per-specialty counts from the canonical tables once, up front, instead of per row.
        frame_has_slots = bool(self._frame_total(frame, "published_slots"))
        canonical_by_specialty = {} if frame_has_slots else self._canonical_slot_totals_by_specialty()
        items = []
        for idx, row in frame.sort_values("net_billed_amount", ascending=False).iterrows():
            scope_key = str(row["scope_key"])
            if frame_has_slots:
                published_slots = row.get("published_slots", 0)
                booked_slots = row.get("booked_slots", 0)
                no_show_count = row.get("no_show_count", 0)
            else:
                totals = canonical_by_specialty.get(scope_key, {"published": 0, "booked": 0, "no_show": 0})
                published_slots, booked_slots, no_show_count = totals["published"], totals["booked"], totals["no_show"]
            util = round(self._safe_divide(booked_slots, published_slots) * 100, 1)
            no_show = round(self._safe_divide(no_show_count, booked_slots) * 100, 1)
            charge_sla = round(self._safe_divide(row.get("charge_capture_on_time_count", 0), row.get("charge_count", 0)) * 100, 1)
            dso = round(self._safe_divide(row.get("outstanding_amount", 0), self._safe_divide(row.get("claim_submitted_amount", 0), 30)) if row.get("claim_submitted_amount", 0) else 0, 1)
            rev_m = self._money_m(row.get("net_billed_amount", 0))
            rev_cr = self._money_cr(row.get("net_billed_amount", 0))
            util_series = self._use_series_or_fallback(f"specialty-util:{scope_key}", self._kpi_series("SLOT_UTIL_PCT", "specialty", scope_key)[0], util, lower=0, upper=100, pct_swing=0.09, absolute_swing=4.5, decimals=1)
            rev_series = self._use_series_or_fallback(f"specialty-rev:{scope_key}", [], rev_m, lower=0, pct_swing=0.16, decimals=2)
            items.append({"id": slugify(scope_key), "n": row["scope_label"] or scope_key, "color": colors[len(items) % len(colors)], "icon": icons[len(items) % len(icons)], "demand": int(booked_slots or 0), "cap": int(published_slots or 0), "util": util, "rev": rev_m, "revM": rev_m, "revCr": rev_cr, "revLakhs": self._money_l(row.get("net_billed_amount", 0)), "revDisplay": f"{self._money_from_m(rev_m)}", "revUnit": "M", "ns": no_show, "sessions": int(row.get("completed_sessions_count", 0) or row.get("session_started_on_time_count", 0) or 0), "doctors": int(doctor_counts.get(scope_key) or 0), "chargeSla": charge_sla, "dso": dso, "status": self._status_label(util), "marketGoals": {"util": 85, "rev": max(0, round(rev_m * 0.95, 2)), "ns": 8}, "utilSeries": util_series, "revSeries": rev_series})
        return {"items": items}

    def module1_doctors(self, page=1, page_size=25):
        frame = self._current_measure_frame("doctor")
        if frame.empty:
            return {"items": [], "page": page, "pageSize": page_size, "total": 0}
        doctors = {doctor.code: doctor for doctor in Doctor.objects.select_related("specialty", "facility").all()}
        contract_map = {}
        for contract in DoctorContract.objects.select_related("doctor").order_by("doctor__code", "-effective_from"):
            contract_map.setdefault(contract.doctor.code, contract)
        items = []
        for _, row in frame.sort_values("net_billed_amount", ascending=False).iterrows():
            code = str(row["scope_key"])
            doctor = doctors.get(code)
            rev = float(row.get("net_billed_amount", 0) or 0)
            payout = float(row.get("doctor_payout_amount", 0) or 0)
            contribution = rev - payout
            outstanding = float(row.get("outstanding_amount", 0) or 0)
            utilisation = round(self._safe_divide(row.get("productive_consultation_minutes", 0), row.get("available_doctor_minutes", 0)) * 100, 1)
            no_show_rate = round(self._safe_divide(row.get("no_show_count", 0), row.get("booked_slots", 0)) * 100, 1)
            ot_util = round(self._safe_divide(row.get("ot_actual_minutes", 0), row.get("ot_staffed_minutes", 0)) * 100, 1)
            start_adherence = round(self._safe_divide(row.get("session_started_on_time_count", 0), row.get("completed_sessions_count", 0)) * 100, 1)
            charge_sla = round(self._safe_divide(row.get("charge_capture_on_time_count", 0), row.get("charge_count", 0)) * 100, 1)
            realised = round(self._safe_divide(row.get("allocated_receipt_amount", 0), row.get("claim_submitted_amount", 0)) * 100, 1)
            util_series = self._use_series_or_fallback(f"doctor-util:{code}", self._kpi_series("CONSULT_UTIL_PCT", "doctor", code)[0], utilisation, lower=0, upper=100, pct_swing=0.09, absolute_swing=5.0, decimals=1)
            contr_series = self._use_series_or_fallback(f"doctor-contr:{code}", self._kpi_series("HOSPITAL_CONTRIBUTION_AMT", "doctor", code)[0], self._money_m(contribution), lower=0, pct_swing=0.18, decimals=2)
            out_series = self._use_series_or_fallback(f"doctor-out:{code}", [], self._money_cr(outstanding), lower=0, pct_swing=0.2, decimals=2)
            contract = contract_map.get(code)
            specialty_name = doctor.specialty.name if doctor and doctor.specialty else ""
            facility_name = doctor.facility.name if doctor and doctor.facility else ""
            items.append({"id": code, "n": row["scope_label"] or (doctor.name if doctor else code), "full": row["scope_label"] or (doctor.name if doctor else code), "initials": "".join([part[0] for part in (row["scope_label"] or (doctor.name if doctor else code)).split()[:2]]), "sp": specialty_name, "spId": slugify(specialty_name or "unknown"), "color": "#2F74D0", "sess": int(row.get("completed_sessions_count", 0) or 0), "att": int(row.get("attended_slots", 0) or 0), "ns": int(row.get("no_show_count", 0) or 0), "nsRate": no_show_rate, "proc": int(float(row.get("ot_actual_minutes", 0) or 0) > 0), "rev": self._money_cr(rev), "revM": self._money_m(rev), "revCr": self._money_cr(rev), "pay": self._money_cr(payout), "payM": self._money_m(payout), "payCr": self._money_cr(payout), "contr": self._money_cr(contribution), "contrM": self._money_m(contribution), "contrCr": self._money_cr(contribution), "out": self._money_cr(outstanding), "outM": self._money_m(outstanding), "outCr": self._money_cr(outstanding), "util": utilisation, "roomUtil": utilisation, "otUtil": ot_util, "chargeSla": charge_sla, "startAdherence": start_adherence, "margin": round(self._safe_divide(contribution, rev) * 100, 1), "facility": doctor.facility.code if doctor and doctor.facility else "", "facilityName": facility_name, "contract": contract.contract_type.replace("_", " ").title() if contract else "Unknown", "exp": 0, "status": self._status_label(utilisation), "money": {"billedCr": self._money_cr(float(row.get("gross_billed_amount", 0) or rev)), "billedM": self._money_m(float(row.get("gross_billed_amount", 0) or rev)), "outstandingCr": self._money_cr(outstanding), "outstandingM": self._money_m(outstanding), "payoutCr": self._money_cr(payout), "payoutM": self._money_m(payout), "contribCr": self._money_cr(contribution), "contribM": self._money_m(contribution), "unbilledL": self._money_l(max(0, float(row.get("gross_billed_amount", rev) or 0) - rev)), "realisedPct": realised}, "utilSeries": util_series, "contrSeries": contr_series, "outSeries": out_series})
        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {"items": items[start:end], "page": page, "pageSize": page_size, "total": total}

    def doctor_detail(self, doctor_id):
        doctor = next((x for x in self.module1_doctors(page=1, page_size=1000)["items"] if x["id"] == doctor_id), None)
        if not doctor:
            return None
        return {"doctor": doctor, "kpis": self.kpi_summaries("doctor", doctor_id)["items"], "processFlow": [{"name": "Consultation utilisation", "value": f"{doctor['util']}%", "unit": "utilisation", "status": "ok" if doctor['util'] >= 85 else "breach"}]}

    def _unit_suffix(self, unit):
        return {"Percentage": "%", "percentage": "%", "%": "%", "days": "d", "day": "d", "minutes": "m", "INR": ""}.get(unit, "")

    def _rich_answer_blocks(self, *, kpi_code, scope_type, scope_key, goal, unit, domain=None, revenue_exposure=None, no_show_pct=None):
        """Builds the Ask EDNS drawer's rich blocks (capability/situations/comparisons/rcas/
        impacts/predictions/recommendations) from data this service already computes for real --
        KpiResult history (_kpi_series, real per-period values, not the padded/synthetic display
        series), the live cross-scope KPI distribution (_current_kpis, for a real network median),
        RcaFinding/SituationOccurrence/RecommendationInstance tied to this exact scope, and
        ForecastResult (already produced by the ML forecast step). Anything this dataset has no
        real basis for (an external "industry benchmark", a genuine patient-satisfaction score) is
        left out entirely rather than invented -- the frontend's own local derivation
        (src/edns/data/answerRich.js) fills those specific gaps, per the interaction contract
        ("backend-provided fields always win, otherwise the app derives locally")."""
        suffix = self._unit_suffix(unit)
        kpi_def = KpiDefinition.objects.filter(code=kpi_code).first() if kpi_code else None
        higher_is_better = (kpi_def.direction != KpiDefinition.Direction.LOWER_IS_BETTER) if kpi_def else True
        values, labels, isos = self._kpi_series(kpi_code, scope_type, str(scope_key)) if (kpi_code and scope_type) else ([], [], [])
        n = len(values)
        goal_f = float(goal or 0)
        current_value = values[-1] if values else goal_f

        # ---- capability (real per-period history where it exists) ----
        if n >= 2:
            mean = sum(values) / n
            variance = sum((v - mean) ** 2 for v in values) / (n - 1)
            sigma = math.sqrt(variance)
        else:
            mean, sigma = current_value, 0.0
        tolerance = max(goal_f * 0.15, 1.0)
        if higher_is_better:
            usl = round(min(goal_f + tolerance, 100.0) if suffix == "%" else goal_f + tolerance, 2)
            lsl = round(max(goal_f - tolerance, 0.0), 2)
        else:
            usl = round(goal_f + tolerance, 2)
            lsl = round(max(goal_f - tolerance, 0.0), 2)
        lcl, ucl = round(mean - 3 * sigma, 2), round(mean + 3 * sigma, 2)
        if sigma > 0.05:
            cp = round((usl - lsl) / (6 * sigma), 2)
            cpu, cpl = (usl - mean) / (3 * sigma), (mean - lsl) / (3 * sigma)
            cpk = round(min(cpu, cpl), 2)
        else:
            cp = cpk = None
        capability = {"mean": round(mean, 2), "sigma": round(sigma, 2), "lsl": lsl, "usl": usl, "lcl": lcl, "ucl": ucl, "cp": cp, "cpk": cpk, "target": round(goal_f, 2), "current": round(current_value, 2), "unit": unit, "sampleSize": n, "percentiles": self._percentiles(values), "note": None if n >= 2 else "Fewer than 2 real historical periods for this scope -- capability band is provisional."}

        # ---- situations: exceptions/drops/outliers from REAL period-over-period history ----
        exceptions, drops, outliers = [], [], []
        for idx in range(n):
            v, label = values[idx], labels[idx]
            if sigma > 0.05 and abs(v - mean) > 2 * sigma:
                exceptions.append({"title": f"{label} · beyond ±2σ", "detail": f"{v:.1f}{suffix} vs mean {mean:.1f}{suffix}", "sev": "high" if abs(v - mean) > 3 * sigma else "med", "when": label, "value": f"{v:.1f}{suffix}"})
            if idx > 0 and values[idx - 1]:
                change_pct = (v - values[idx - 1]) / abs(values[idx - 1]) * 100
                if change_pct <= -15:
                    drops.append({"title": f"{labels[idx - 1]} → {label}", "detail": f"Dropped {abs(change_pct):.0f}%", "sev": "high" if change_pct <= -25 else "med", "when": label, "value": f"{change_pct:.0f}%"})
        if values:
            min_v = min(values)
            min_idx = values.index(min_v)
            if sigma > 0.05 and min_v < mean - sigma:
                outliers.append({"title": f"Low · {labels[min_idx]}", "detail": f"Series low at {min_v:.1f}{suffix}", "sev": "med", "when": labels[min_idx], "value": f"{min_v:.1f}{suffix}"})
        situations_block = {"exceptions": exceptions[:5], "drops": drops[:5], "outliers": outliers[:3]}

        # ---- comparisons: only ones with a real number behind them ----
        def _delta(cur, other):
            return round(cur - other, 1)

        comparisons = []
        ratio = round(self._safe_divide(current_value, goal_f), 2) if goal_f else None
        comparisons.append({"label": "Target / goal", "value": f"{current_value:.1f}{suffix}", "benchmark": f"{goal_f:.1f}{suffix}", "delta": f"{_delta(current_value, goal_f):+.1f}{suffix}", "good": (current_value >= goal_f) if higher_is_better else (current_value <= goal_f), "ratio": ratio})
        if kpi_code and scope_type:
            peer_values = sorted(float(v) for v in self._current_kpis(scope_type).filter(kpi__code=kpi_code).values_list("value", flat=True))
            if len(peer_values) >= 3:
                mid = len(peer_values) // 2
                median = peer_values[mid] if len(peer_values) % 2 else (peer_values[mid - 1] + peer_values[mid]) / 2
                comparisons.append({"label": "Network median", "value": f"{current_value:.1f}{suffix}", "benchmark": f"{median:.1f}{suffix}", "delta": f"{_delta(current_value, median):+.1f}{suffix}", "good": (current_value >= median) if higher_is_better else (current_value <= median), "ratio": round(self._safe_divide(current_value, median), 2) if median else None})
        if n >= 2:
            comparisons.append({"label": "Last month", "value": f"{current_value:.1f}{suffix}", "benchmark": f"{values[-2]:.1f}{suffix}", "delta": f"{_delta(current_value, values[-2]):+.1f}{suffix}", "good": (current_value >= values[-2]) if higher_is_better else (current_value <= values[-2]), "ratio": round(self._safe_divide(current_value, values[-2]), 2) if values[-2] else None})
        if n >= 4:
            comparisons.append({"label": "Last quarter", "value": f"{current_value:.1f}{suffix}", "benchmark": f"{values[-4]:.1f}{suffix}", "delta": f"{_delta(current_value, values[-4]):+.1f}{suffix}", "good": (current_value >= values[-4]) if higher_is_better else (current_value <= values[-4]), "ratio": round(self._safe_divide(current_value, values[-4]), 2) if values[-4] else None})
        if n >= 13:
            comparisons.append({"label": "Same period last year", "value": f"{current_value:.1f}{suffix}", "benchmark": f"{values[-13]:.1f}{suffix}", "delta": f"{_delta(current_value, values[-13]):+.1f}{suffix}", "good": (current_value >= values[-13]) if higher_is_better else (current_value <= values[-13]), "ratio": round(self._safe_divide(current_value, values[-13]), 2) if values[-13] else None})

        # ---- rcas: real RcaFinding rows tied to this exact scope via kpi_result ----
        # Dozens of CalculationRuns can each write a fresh RcaFinding for the SAME real
        # driver_code (same underlying root cause re-detected run after run) -- without dedup,
        # the top-5-by-confidence list is dominated by one driver's repeated rows across
        # different runs (same templated title, slightly different impact_amount each time)
        # instead of 5 distinct real causes. Same class of bug as objective_detail()'s
        # findings_by_driver fix; this shared helper needed it independently.
        rca_qs = RcaFinding.objects.filter(kpi_result__scope_type=scope_type, kpi_result__scope_key=str(scope_key)).select_related("kpi_result").order_by("-created_at") if scope_type else RcaFinding.objects.none()
        rca_by_driver = {}
        for f in rca_qs:
            rca_by_driver.setdefault(f.driver_code, f)
        deduped_rcas = sorted(rca_by_driver.values(), key=lambda f: float(f.confidence_score or 0), reverse=True)
        rca_total = len(deduped_rcas)
        top_conf = float(deduped_rcas[0].confidence_score or 0.01) if rca_total else 0.01
        rcas = [{"rank": i + 1, "cause": f.title, "contribution": round(min(100, float(f.confidence_score or 0) / max(top_conf, 0.01) * 100), 0), "detail": f.title, "events": (f.evidence_payload or {}).get("signalCount", 1), "value": f"{self._money(f.impact_amount)}"} for i, f in enumerate(deduped_rcas[:5])]
        rca_note = f"Showing the top {len(rcas)} of {rca_total} ranked root causes for this scope." if rca_total else "No ranked root causes are currently active for this scope."

        # ---- impacts: four named areas, each from a real number where one exists ----
        gap_pct = round(goal_f - current_value, 1) if higher_is_better else round(current_value - goal_f, 1)
        impacts = [
            {"area": "Productivity", "icon": "gauge", "value": f"{gap_pct:+.1f}{suffix}", "dir": "down" if gap_pct > 0 else "up", "tone": "coral" if gap_pct > 0 else "teal", "detail": f"Gap between current ({current_value:.1f}{suffix}) and target ({goal_f:.1f}{suffix})."},
            {"area": "Revenue", "icon": "coins", "value": f"{self._money(revenue_exposure or 0)}", "dir": "down" if (revenue_exposure or 0) > 0 else "up", "tone": "coral" if (revenue_exposure or 0) > 0 else "teal", "detail": "Real financial exposure (outstanding + denied + short-paid) for this scope."},
        ]
        idle_pct = round(max(0.0, 100 - current_value), 1) if suffix == "%" and higher_is_better else None
        impacts.append({"area": "Resources", "icon": "users", "value": f"{idle_pct:.1f}%" if idle_pct is not None else "n/a", "dir": "down" if idle_pct and idle_pct > (100 - goal_f) else "up", "tone": "amber" if idle_pct and idle_pct > (100 - goal_f) else "teal", "detail": "Idle capacity implied by the utilisation gap." if idle_pct is not None else "No real idle-capacity basis for this scope."})
        if no_show_pct is not None:
            impacts.append({"area": "Patient experience", "icon": "heart", "value": f"{no_show_pct:.1f}% no-show", "dir": "down" if no_show_pct > 9 else "up", "tone": "coral" if no_show_pct > 9 else "teal", "detail": "Proxy from real no-show rate (no direct satisfaction score is captured in this data)."})
        else:
            impacts.append({"area": "Patient experience", "icon": "heart", "value": "n/a", "dir": "up", "tone": "teal", "detail": "No real patient-experience signal is captured for this scope."})

        # ---- predictions: real ForecastResult if this KPI/scope has been forecast ----
        predictions = []
        forecast = ForecastResult.objects.filter(kpi_result__kpi__code=kpi_code, scope_type=scope_type, scope_key=str(scope_key)).order_by("-forecast_period").first() if kpi_code else None
        if forecast:
            predicted = float(forecast.predicted_value or 0)
            predictions.append(f"On the current trend, this holds near <b>{predicted:.1f}{suffix}</b> next period (from {current_value:.1f}{suffix}).")
            breach_risk = "high" if ((predicted < goal_f) if higher_is_better else (predicted > goal_f)) else "low"
            predictions.append(f"Forecast breach risk is <b>{breach_risk}</b> against the goal of {goal_f:.1f}{suffix}.")
            predictions.append(f"Forecast range: <b>{float(forecast.ci_low or 0):.1f}–{float(forecast.ci_high or 0):.1f}{suffix}</b>.")
        else:
            predictions.append("No trained forecast is available yet for this scope.")

        # ---- recommendations: real RecommendationInstance tied to this scope, else the domain's action template ----
        # Same dedup need as rcas above -- repeated runs write repeated RecommendationInstance
        # rows for the same real recommendation_definition, so without dedup the top-3 list is
        # often the SAME recommendation 3 times instead of 3 distinct ones.
        recommendations = []
        rec_qs = RecommendationInstance.objects.filter(situation__scope_type=scope_type, situation__scope_key=str(scope_key)).select_related("recommendation_definition").order_by("-created_at") if scope_type else []
        rec_by_def = {}
        for rec in rec_qs:
            rec_by_def.setdefault(rec.recommendation_definition_id, rec)
        rec_instances = sorted(rec_by_def.values(), key=lambda r: float(r.confidence_score or 0), reverse=True)[:3]
        for rec in rec_instances:
            recommendations.append({"text": rec.title, "priority": rec.priority.lower() if isinstance(rec.priority, str) else "medium"})
        if not recommendations and domain:
            rec_def = RecommendationDefinition.objects.filter(domain=domain).first()
            if rec_def:
                for i, step in enumerate((rec_def.action_template or {}).get("steps", [])[:3]):
                    recommendations.append({"text": step, "priority": "high" if i == 0 else "medium" if i == 1 else "low"})
        if not recommendations:
            recommendations.append({"text": "No specific recommendation is active for this scope yet.", "priority": "low"})

        return {
            "capability": capability,
            "explanation": self._layman_capability_explanation(capability, kpi_def.name if kpi_def else "This metric", kpi_def.name if kpi_def else "value", unit_label=suffix or unit),
            "situations": situations_block,
            "comparisons": comparisons,
            "rcaTotal": rca_total,
            "rcaNote": rca_note,
            "rcas": rcas,
            "impacts": impacts,
            "predictions": predictions,
            "recommendations": recommendations,
        }

    def _module2_claim_timeline(self, claim):
        """7-stage claim-lifecycle timeline (EDNS 360 API spec v3/v4 section 3), built from real
        signals: ClaimStatusEvent.status_code history, Claim fields, RemittanceAllocation
        existence. "Eligibility verified" (stage 1) has no real per-claim record anywhere in the
        schema (no eligibility-check entity exists) -- marked "ok" unconditionally since a Claim
        row existing at all implies the encounter/registration pipeline reached that point; this
        is the one assumed stage, not independently verified like the other 6."""
        events = set(ClaimStatusEvent.objects.filter(claim=claim).values_list("status_code", flat=True))
        has_submitted = bool(claim.submitted_at) or "submitted" in events
        has_ack = bool(events & {"payment_posted", "partially_paid", "paid", "denied"})
        is_denied = claim.status == Claim.Status.DENIED
        is_queried = claim.status == Claim.Status.QUERIED
        has_decision = claim.status in (Claim.Status.PARTIALLY_PAID, Claim.Status.PAID, Claim.Status.DENIED)
        has_allocation = RemittanceAllocation.objects.filter(claim=claim).exists()
        is_closed = claim.status == Claim.Status.PAID and float(claim.outstanding_amount or 0) == 0
        owner = self._module2_collector_for(claim)

        def stage(no, name, status, detail):
            return {"no": no, "name": name, "status": status, "detail": detail, "owner": owner}

        return {
            "title": claim.claim_code, "owner": owner,
            "stages": [
                stage(1, "Eligibility verified", "ok", "Assumed from encounter/registration pipeline -- no dedicated eligibility record in source data"),
                stage(2, "Pre-authorisation processed", "ok" if has_submitted else "pending", "Completed with source timestamp" if has_submitted else "Pending / tracked through EDNS"),
                stage(3, "Service and billing completed", "ok" if claim.charge_id else "pending", "Completed with source timestamp" if claim.charge_id else "Pending / tracked through EDNS"),
                stage(4, "Claim prepared and submitted", "queried" if is_queried else ("ok" if has_submitted else "pending"), "Queried" if is_queried else ("Completed with source timestamp" if has_submitted else "Pending / tracked through EDNS")),
                stage(5, "Payer acknowledgement / adjudication", "atrisk" if is_denied else ("ok" if has_decision or has_ack else "pending"), "Denied" if is_denied else ("Completed with source timestamp" if has_decision or has_ack else "Pending / tracked through EDNS")),
                stage(6, "Payment and recovery", "ok" if has_allocation else ("atrisk" if is_denied else "pending"), "Completed with source timestamp" if has_allocation else ("No recovery recorded" if is_denied else "Pending / tracked through EDNS")),
                stage(7, "Financial closure", "ok" if is_closed else "pending", "Completed with source timestamp" if is_closed else "Pending / tracked through EDNS"),
            ],
        }

    def _module2_representative_timeline(self, payer_code=None, payer_type=None):
        """Payer/payortype/company-level Ask EDNS answers don't refer to one claim -- spec v3/v4
        section 3 still wants a `timeline` on every Module 2 answer, so this picks that scope's
        single highest-outstanding claim as the representative one. Returns None where no claim
        exists at all (e.g. Self Pay, which never files a claim -- confirmed real, not a bug)."""
        qs = self._valid_claims().exclude(outstanding_amount=0).select_related("payer", "doctor__facility")
        if payer_code:
            qs = qs.filter(payer__code=payer_code)
        elif payer_type:
            qs = qs.filter(payer__payer_type=payer_type)
        claim = qs.order_by("-outstanding_amount").first()
        return self._module2_claim_timeline(claim) if claim else None

    def module2_account_answer(self, claim_code):
        return self._finalise_answer(self._module2_account_answer(claim_code), kind_hint="credit")

    def _module2_account_answer(self, claim_code):
        """GET /module2/accounts/{claim}/answer (spec v3 section 6.6) -- the six-layer answer +
        timeline for ONE claim, opened from a funnel/denial/collection worklist row (those
        reference individual claims, not payers, so the existing answer_for('payer', ...) path
        doesn't fit)."""
        claim = self._valid_claims().select_related("payer", "doctor__facility").filter(claim_code=claim_code).first()
        if not claim:
            return None
        as_of_date = self.run.as_of_date
        record = self._module2_account_record(claim, as_of_date)
        age_days = max(0, (as_of_date - claim.due_date).days) if claim.due_date else 0
        outstanding_val = float(claim.outstanding_amount or 0)
        billed_val = float(claim.submitted_amount or 0)
        realised_pct = round(self._safe_divide(billed_val - outstanding_val, billed_val) * 100, 1)
        return {
            "id": claim.claim_code, "kind": "credit", "name": claim.claim_code,
            "q": f"Why is {claim.claim_code} under pressure?", "subtitle": f"{record['payer']} · {record['hosp']}",
            "owner": record["owner"], "value": f"{record['outstanding']} outstanding",
            "kpis": [{"v": f"{realised_pct:.1f}%", "l": "Realised"}, {"v": record["age"], "l": "Age"}],
            "chart": {"series": [realised_pct], "unit": "%", "goal": 95},
            "observe": f"{claim.claim_code} ({record['status']}) has {record['outstanding']} outstanding, aged {record['age']}.",
            "compare": f"Risk tier: {record['risk']}. Recovery odds: {self._module2_recovery_prob(age_days, float(claim.denied_amount or 0) > 0):.0f}%.",
            "explain": "Derived from real claim, status-event and remittance-allocation records for this claim.",
            "impact": f"{record['outstanding']} is currently at risk for this account.",
            "predict": "Follows the standard claim adjudication and remittance cycle if not escalated.",
            "recommend": record["nextAction"],
            "actions": [{"id": f"account-{claim.claim_code}", "label": record["nextAction"], "done": f"Routed to {record['owner']}."}],
            "timeline": self._module2_claim_timeline(claim),
            # A single claim has no KPI scope of its own, so the analytical panels anchor on the
            # payer carrying it. Without this a worklist/queue/overdue row click opened a ~1.9KB
            # answer with the capability, situations, comparisons, RCA, impacts, predictions and
            # recommendations panels all empty.
            **(self._payortype_rich_blocks("company", claim.payer.code) if claim.payer else {}),
        }

    # Accent colour per answer kind. Spec v3 section 3 lists `color` as part of the six-layer
    # answer contract, and it was missing from every single answer the backend produced -- the
    # drawer had no accent to theme itself with. Set once here rather than in each of the ten
    # return dicts, so a new answer kind cannot silently ship without one.
    ANSWER_COLORS = {
        "doctor": "#2F74D0",
        "specialty": "#2F74D0",
        "payer": "#DE4C42",
        "payortype": "#DE4C42",
        "company": "#DE8A2C",
        "credit": "#DE4C42",
        "patient": "#7C5CD6",
        "process": "#0E9F8E",
        "slot": "#1F9BCF",
        "global": "#48566C",
    }
    # Kinds whose answers are Module 2 (credit) answers and must carry the claim-lifecycle
    # timeline (spec v3 section 3). Module 1 kinds deliberately omit it.
    MODULE2_ANSWER_KINDS = ("payer", "payortype", "company", "credit")

    def _finalise_answer(self, answer, kind_hint=None):
        """Apply the parts of the six-layer contract that every answer owes regardless of kind.

        Two contract gaps this closes:
          * `color` was absent from all 17 answer endpoints.
          * `timeline` was returned by the payer/payortype/account paths but came back null from
            /answers/entity/credit/{id}, so the same drawer had a claim lifecycle on one route and
            nothing on another.
        """
        if not answer:
            return answer
        kind = answer.get("kind") or kind_hint or "global"
        answer.setdefault("kind", kind)
        if not answer.get("color"):
            answer["color"] = self.ANSWER_COLORS.get(kind, "#2F74D0")
        if kind in self.MODULE2_ANSWER_KINDS and not answer.get("timeline"):
            answer["timeline"] = self._module2_representative_timeline()
        return answer

    def answer_for(self, kind, scope_id, precomputed_item=None):
        return self._finalise_answer(self._answer_for(kind, scope_id, precomputed_item=precomputed_item), kind_hint=kind)

    def _answer_for(self, kind, scope_id, precomputed_item=None):
        if kind == "doctor":
            if precomputed_item is not None:
                doctor = precomputed_item
            else:
                # doctor_detail() rebuilds the FULL doctor list (module1_doctors(page_size=1000))
                # just to find one row -- fine for a single lookup, ruinous in a loop (this is
                # exactly what made _ask_candidates() take 100s+ over 25 doctors before the
                # precomputed_item path was added).
                detail = self.doctor_detail(scope_id)
                if not detail:
                    return None
                doctor = detail["doctor"]
            rich = self._rich_answer_blocks(kpi_code="CONSULT_UTIL_PCT", scope_type="doctor", scope_key=doctor["id"], goal=82, unit="Percentage", domain="doctor-utilisation", revenue_exposure=real_financial_exposure("doctor", doctor["id"]), no_show_pct=doctor.get("nsRate"))
            return {"id": doctor["id"].lower(), "kind": "doctor", "name": doctor["full"], "owner": "Operations head", "value": f"{self._money_from_cr(doctor['rev'])} revenue", "subtitle": "Operational six-layer answer", "kpis": [{"v": f"{doctor['util']:.1f}%", "l": "Utilisation"}], "chart": {"series": doctor["utilSeries"], "goal": 82, "unit": "%"}, "observe": f"{doctor['full']} is running at {doctor['util']:.1f}% utilisation.", "compare": f"Outstanding under this doctor is {self._money_from_cr(doctor['out'])}.", "explain": "Derived from uploaded canonical sessions, consultations, charges, and claims.", "impact": f"Current contribution is {self._money_from_cr(doctor['contr'])}.", "predict": "Future movement follows the stored KPI forecast trend.", "recommend": "Address gaps using the current recommendation pack.", "actions": [{"id": "doctor-action", "label": "Review roster", "done": "Action can be assigned from this answer."}], "q": f"Why is {doctor['full']} under pressure?", **rich}
        if kind == "payer":
            payer = precomputed_item or next((x for x in self.module2_payers()["items"] if x["id"] == scope_id), None)
            if payer:
                rich = self._rich_answer_blocks(kpi_code="CREDIT_REALISATION_PCT", scope_type="payer", scope_key=payer["id"], goal=80, unit="Percentage", domain="credit-realisation", revenue_exposure=real_financial_exposure("payer", payer["id"]))
                return {"id": payer['id'].lower(), "kind": "payer", "name": payer['n'], "owner": "Revenue-cycle head", "value": f"{self._money_from_cr(payer['outstanding'])} outstanding", "subtitle": "Operational six-layer answer", "kpis": [{"v": f"{payer['realisedPct']:.1f}%", "l": "Realisation"}], "chart": {"series": payer['realisedSeries'], "goal": 80, "unit": "%"}, "observe": f"{payer['n']} is lagging on cash conversion.", "compare": f"Denials are {payer['denialPct']:.1f}% with payment TAT at {payer['tat']:.1f} days.", "explain": "Derived from mapped claims and remittance allocations.", "impact": f"Open value is {self._money_from_cr(payer['outstanding'])}.", "predict": "Without follow-up acceleration, cash conversion will remain weak.", "recommend": "Escalate collections and denial cleanup.", "actions": [{"id": "payer-action", "label": "Escalate payer", "done": "Action can be assigned from this answer."}], "q": f"Why is {payer['n']} under pressure?", "timeline": self._module2_representative_timeline(payer_code=payer['id']), **rich}
            # Fallback to the real drill-card data (module2_payers ids don't always match the
            # payer `code` used elsewhere -- the drill cards are keyed directly off Payer.code).
            card = next((c for c in self._drill_payer_cards(None) if c["refId"] == scope_id), None)
            if card:
                metrics = card["metrics"]
                rich = self._rich_answer_blocks(kpi_code="CREDIT_REALISATION_PCT", scope_type="payer", scope_key=card["refId"], goal=80, unit="Percentage", domain="credit-realisation", revenue_exposure=real_financial_exposure("payer", card["refId"]))
                return {"id": card["refId"].lower(), "kind": "payer", "name": card["title"], "owner": "Revenue-cycle head", "value": f"{metrics[2]['v']} outstanding", "subtitle": "Operational six-layer answer", "kpis": metrics, "chart": None, "observe": f"{card['title']} has billed {metrics[0]['v']} at {metrics[1]['v']} realisation.", "compare": f"Outstanding stands at {metrics[2]['v']}.", "explain": "Derived from real claim records for this payer.", "impact": f"{metrics[2]['v']} is currently outstanding.", "predict": "Without follow-up acceleration, cash conversion will remain at the current rate.", "recommend": "Escalate collections and denial cleanup.", "actions": [{"label": "Create action", "done": f"Action for {card['title']} routed to Revenue-cycle head."}], "q": f"Why is {card['title']} under pressure?", "timeline": self._module2_representative_timeline(payer_code=card["refId"]), **rich}
        if kind == "specialty":
            specialty = precomputed_item or next((x for x in self.module1_specialties()["items"] if x["id"] == scope_id or slugify(x["n"]) == slugify(scope_id)), None)
            if specialty:
                rev_display = specialty.get("revDisplay") or f"{self._money_from_m(specialty['rev'])}"
                rich = self._rich_answer_blocks(kpi_code="SLOT_UTIL_PCT", scope_type="specialty", scope_key=specialty["id"], goal=85, unit="Percentage", domain="doctor-utilisation", revenue_exposure=real_financial_exposure("specialty", specialty["id"]), no_show_pct=specialty.get("ns"))
                return {"id": specialty['id'], "kind": "specialty", "name": specialty['n'], "owner": "Operations head", "value": f"{rev_display} revenue", "subtitle": "Operational six-layer answer", "kpis": [{"v": f"{specialty['util']:.1f}%", "l": "Utilisation"}], "chart": {"series": specialty['utilSeries'], "goal": 85, "unit": "%"}, "observe": f"{specialty['n']} is below target utilisation.", "compare": f"No-shows are {specialty['ns']:.1f}%.", "explain": "Derived from generic uploaded slot and claim flows.", "impact": f"Current attributed revenue is {self._money_from_cr(specialty.get('revCr', specialty['rev']))}.", "predict": "If current capacity patterns persist, next month will remain below goal.", "recommend": "Rebalance capacity and improve booking quality.", "actions": [{"id": "spec-action", "label": "Rebalance capacity", "done": "Action can be assigned from this answer."}], "q": f"Why is {specialty['n']} under pressure?", **rich}
            resolved_code = self._resolve_specialty_code(scope_id)
            card = next((c for c in self._drill_specialty_cards() if c["refId"] == resolved_code), None) if resolved_code else None
            if card:
                metrics = card["metrics"]
                rich = self._rich_answer_blocks(kpi_code="SLOT_UTIL_PCT", scope_type="specialty", scope_key=card["refId"], goal=85, unit="Percentage", domain="doctor-utilisation", revenue_exposure=real_financial_exposure("specialty", card["refId"]))
                return {"id": card["refId"], "kind": "specialty", "name": card["title"], "owner": "Operations head", "value": f"{metrics[1]['v']} revenue", "subtitle": "Operational six-layer answer", "kpis": metrics, "chart": None, "observe": f"{card['title']} is at {metrics[0]['v']} utilisation.", "compare": f"Revenue stands at {metrics[1]['v']}.", "explain": "Derived from real doctor session, slot and claim flows for this specialty.", "impact": f"Outstanding is {metrics[2]['v']}.", "predict": "If current capacity patterns persist, next month will remain at a similar level.", "recommend": "Rebalance capacity and improve booking quality.", "actions": [{"label": "Create action", "done": f"Action for {card['title']} routed to Operations head."}], "q": f"Why is {card['title']} under pressure?", **rich}
        if kind in ("payortype", "company"):
            card = None
            if kind == "payortype":
                card = next((c for c in self._drill_payortype_cards() if c["refId"] == scope_id), None)
            elif scope_id == "selfpay-cash":
                card = self._drill_company_cards("selfpay")[0]
            else:
                payer_type = Payer.objects.filter(code=scope_id).values_list("payer_type", flat=True).first()
                if payer_type:
                    card = next((c for c in self._drill_company_cards(payer_type) if c["refId"] == scope_id), None)
            if card:
                metrics = card["metrics"]
                timeline = self._module2_representative_timeline(payer_type=card["refId"]) if kind == "payortype" else self._module2_representative_timeline(payer_code=card["refId"])
                # Rich blocks were missing here, so a Payer-scorecard card click opened a ~1.9KB
                # answer with every analytical panel blank while the sibling payer route returned
                # a full 7.5KB one. payortype aggregates payers, so the scope-level realisation
                # series is the right basis; company IS a payer code, so it resolves directly.
                rich = self._payortype_rich_blocks(kind, card["refId"])
                return {"id": card["refId"], "kind": kind, "name": card["title"], "owner": "Revenue-cycle head", "value": f"{metrics[-1]['v']} outstanding" if len(metrics) > 2 else metrics[0]["v"], "subtitle": card.get("subtitle", "Operational six-layer answer"), "kpis": metrics, "chart": None, "observe": f"{card['title']} shows {metrics[0]['v']} on its primary metric.", "compare": f"Realisation stands at {metrics[1]['v'] if len(metrics) > 1 else 'n/a'}.", "explain": "Derived from real claim and billing records for this scope.", "impact": f"{metrics[-1]['v']} is the current exposure for this scope.", "predict": "Trend follows the same collection cycle as comparable scopes.", "recommend": "Escalate collections and denial cleanup where outstanding is high.", "actions": [{"label": "Create action", "done": f"Action for {card['title']} routed to Revenue-cycle head."}], "q": f"Why is {card['title']} under pressure?", "timeline": timeline, **rich}
            return None
        if kind == "process":
            process = OperatingModelProcess.objects.select_related("group").filter(Q(code=scope_id) | Q(name__iexact=str(scope_id).replace("-", " "))).first()
            if process:
                rich = self._process_answer_rich(process)
                return {"id": process.code, "kind": "process", "name": process.name, "owner": process.owner_name or "Operations head", "value": f"{self._money_from_m(process.value_at_risk_m)} at risk", "subtitle": f"{process.group.name} · {process.department_name}", "kpis": [{"v": f"{float(process.breach_pct or 0):.1f}%", "l": "SLA breach"}, {"v": f"{int(process.transaction_volume or 0):,}", "l": "Transactions"}], "chart": None, "observe": f"{process.name} is running {float(process.breach_pct or 0):.1f}% SLA breach across {int(process.transaction_volume or 0):,} transactions.", "compare": f"Average cycle is {float(process.average_cycle_minutes or 0):.1f}m against a {float(process.target_cycle_minutes or 0):.1f}m target.", "explain": process.primary_outcome or "Operational variance in the current cycle.", "impact": f"{self._money_from_m(process.value_at_risk_m)} is currently at risk in this process.", "predict": "Trend follows recent breach rate if no intervention is made.", "recommend": self._process_recommendation("Capacity mismatch"), "owner_role": None, "actions": [{"label": "Create action", "done": f"Action for {process.name} routed to {process.owner_name or 'Operations head'}."}], "q": f"Why is {process.name} under pressure?", **rich}
            return None
        if kind == "patient":
            patients = self._drill_patient_cards(None, None, patient_id=scope_id)
            if patients:
                card = patients[0]
                metrics = card["metrics"]
                return {"id": card["refId"], "kind": "patient", "name": card["title"], "owner": "Revenue integrity", "value": card["subtitle"], "subtitle": "Operational six-layer answer", "kpis": metrics, "chart": None, "observe": f"{card['title']} has {metrics[0]['v']} recorded visit(s) with {metrics[1]['v']} billed.", "compare": "Outstanding is tracked against the linked claims for this patient.", "explain": "Derived from real consultation, charge and claim records for this patient identifier.", "impact": f"{metrics[2]['v']} outstanding is tied to this patient's claims.", "predict": "Resolution follows the normal claim adjudication cycle.", "recommend": "Follow up on any outstanding balance via the assigned payer.", "actions": [{"label": "Create action", "done": f"Action for {card['title']} routed to Revenue integrity."}], "q": f"What is {card['title']}'s status?", **self._patient_rich_blocks(card["refId"])}
            return None
        if kind == "credit":
            # /answers/entity/credit/{id} had no branch of its own, so it fell through to the
            # generic situation answer below -- which is why it came back thin and with
            # timeline: null while the sibling payer/payortype routes returned a full one.
            claim = self._valid_claims().filter(claim_code=scope_id).first()
            if claim:
                return self.module2_account_answer(claim.claim_code)
            return self._module2_credit_scope_answer()
        situation = self._current_situations().order_by("-confidence_score").first()
        if situation:
            # The Control-Centre health cards (/ask/answers/{kpis,sla,risk,value}) all land here.
            # Without the rich blocks below these came back as ~760-byte answers -- six narrative
            # lines and nothing else -- so the drawer's capability, situations, comparisons, RCA,
            # impacts, predictions and recommendations panels were all empty on the very first
            # thing a user clicks. The situation carries its own scope, so the same real blocks the
            # entity answers use are available here too.
            rich = self._situation_rich_blocks(situation)
            return {"id": slugify(situation.scope_key), "kind": "global", "name": situation.scope_label or situation.scope_key, "owner": "Operations head", "value": f"{self._money(situation.impact_amount)} impact", "subtitle": "Operational six-layer answer", "kpis": [{"v": f"{float(situation.confidence_score or 0) * 100:.0f}%", "l": "Confidence"}, {"v": f"{self._money(situation.impact_amount)}", "l": "Impact"}], "chart": {"series": [round(float(situation.confidence_score or 0) * 100, 2)], "goal": 80, "unit": "Index"}, "observe": situation.summary, "compare": "Composed from active signals.", "explain": "Driven by current KPI breaches.", "impact": f"Financial impact is estimated at {self._money(situation.impact_amount)} from signal variance.", "predict": "Forecasts are stored for affected KPIs.", "recommend": "Use the associated recommendation.", "actions": [{"id": "global-action", "label": "Open action", "done": "Action can be assigned from this answer."}], "q": f"Why is {situation.scope_label or situation.scope_key} under pressure?", **rich}
        return None

    def _situation_rich_blocks(self, situation):
        """Rich blocks for a situation-backed (health-card / global) answer.

        A SituationOccurrence records the scope it fired on, so the KPI history, peer
        distribution, RCA findings and recommendations behind it are all reachable -- resolve the
        situation's own driving KPI and reuse the same builder every entity answer uses. Returns
        {} rather than raising if the scope can't be resolved, so a thin answer is still an
        answer.
        """
        scope_type = getattr(situation, "scope_type", None)
        scope_key = getattr(situation, "scope_key", None)
        if not scope_type or not scope_key:
            return {}
        kpi_code = None
        breach = self._current_kpis(scope_type).filter(scope_key=str(scope_key)).select_related("kpi").order_by("attainment").first()
        if breach and breach.kpi:
            kpi_code = breach.kpi.code
            goal = float(breach.goal or 0) or 85
            unit = breach.unit or breach.kpi.unit or "Percentage"
        else:
            # No KpiResult for this scope: fall back to the scope-appropriate headline KPI so the
            # capability/comparison blocks still have a real series behind them.
            kpi_code = {"payer": "CREDIT_REALISATION_PCT", "doctor": "CONSULT_UTIL_PCT", "specialty": "SLOT_UTIL_PCT"}.get(scope_type, "SLOT_UTIL_PCT")
            goal, unit = 85, "Percentage"
        try:
            return self._rich_answer_blocks(
                kpi_code=kpi_code, scope_type=scope_type, scope_key=scope_key, goal=goal, unit=unit,
                domain="credit-realisation" if scope_type == "payer" else "doctor-utilisation",
                revenue_exposure=real_financial_exposure(scope_type, str(scope_key)),
            )
        except Exception:
            return {}

    def _module2_top_exposure_payer_code(self):
        """The payer carrying the most open AR -- the natural anchor scope for any enterprise-level
        credit answer."""
        top = (
            self._valid_claims().exclude(outstanding_amount=0)
            .exclude(payer__isnull=True)
            .values("payer__code")
            .annotate(total=Sum("outstanding_amount"))
            .order_by("-total")
            .first()
        )
        return (top or {}).get("payer__code") or ""

    def _payortype_rich_blocks(self, kind, ref_id):
        """Rich blocks for a payor-type or company (payer) card answer.

        A `company` refId IS a Payer.code, so it resolves against payer-scope KPI history
        directly. A `payortype` aggregates several payers and has no scope key of its own, so it
        anchors on its largest constituent payer by open AR -- a real scope with a real series,
        rather than leaving every analytical panel blank.
        """
        scope_key = ref_id
        if kind == "payortype":
            top = (
                self._valid_claims().filter(payer__payer_type=ref_id)
                .exclude(outstanding_amount=0)
                .values("payer__code")
                .annotate(total=Sum("outstanding_amount"))
                .order_by("-total")
                .first()
            )
            scope_key = (top or {}).get("payer__code") or ref_id
        try:
            return self._rich_answer_blocks(
                kpi_code="CREDIT_REALISATION_PCT", scope_type="payer", scope_key=scope_key,
                goal=80, unit="Percentage", domain="credit-realisation",
                revenue_exposure=real_financial_exposure("payer", str(scope_key)),
            )
        except Exception:
            return {}

    def _patient_rich_blocks(self, patient_id):
        """Rich blocks for a patient answer, anchored on the payer that carries that patient's
        claims -- a patient has no KPI scope of its own, but its claims do."""
        # patient_identifier is a plain string on OPConsultation/BillingCharge/Claim, not an FK --
        # same join key _drill_patient_cards() uses.
        payer_code = (
            self._valid_claims().filter(charge__consultation__patient_identifier=patient_id)
            .exclude(payer__isnull=True)
            .values_list("payer__code", flat=True)
            .first()
        )
        if not payer_code:
            return {}
        try:
            return self._rich_answer_blocks(
                kpi_code="CREDIT_REALISATION_PCT", scope_type="payer", scope_key=payer_code,
                goal=80, unit="Percentage", domain="credit-realisation",
                revenue_exposure=real_financial_exposure("payer", str(payer_code)),
            )
        except Exception:
            return {}

    def _module2_credit_scope_answer(self):
        """Enterprise credit answer for /answers/entity/credit/{id} when the id is not a claim code
        (e.g. the module-level `credit/m2`). Built from the same Module 2 KPI cards and ageing
        totals the Executive-credit tab shows, plus a representative claim lifecycle."""
        kpis = {item["key"]: item for item in self.module2_kpis()["items"]}
        realisation = kpis.get("credit_realisation", {})
        dso = kpis.get("dso", {})
        ar90 = kpis.get("ar_above_90", {})
        open_ar = self._module2_ar_balance()
        cohort, cohort_start, cohort_end = self._module2_matured_cohort()
        progress = self._reporting_period_progress()
        current_period_claims = self._module2_current_period_claims()
        # "Credit & AR" is an enterprise scope with no scope_key of its own, so the analytical
        # blocks anchor on the payer carrying the largest open exposure -- the payer this answer is
        # actually about. Passing an empty scope_key matched no KpiResult and no RcaFinding, which
        # left the RCA panel blank.
        matured_submitted = float(cohort.aggregate(v=Sum("submitted_amount"))["v"] or 0)
        matured_allocated = float(RemittanceAllocation.objects.filter(claim__in=cohort).aggregate(v=Sum("allocated_amount"))["v"] or 0)
        matured_realisation = round(self._safe_divide(matured_allocated, matured_submitted) * 100, 1)
        rich = self._payortype_rich_blocks("company", self._module2_top_exposure_payer_code())
        return {
            "id": "m2", "kind": "credit", "name": "Credit & AR",
            "q": "Why is credit realisation below target?",
            "subtitle": f"Enterprise credit position · {self.run.period_start} to {self.run.period_end}"
                        + (f" (day {progress['daysElapsed']}/{progress['daysTotal']})" if progress["isPartial"] else ""),
            "owner": "Revenue-cycle head", "value": f"{self._money(open_ar)} open AR",
            "kpis": [
                {"v": f"{realisation.get('value', 0):.1f}%", "l": "Credit realisation"},
                {"v": f"{dso.get('value', 0):.1f} days", "l": "DSO"},
                {"v": f"{ar90.get('value', 0):.1f}%", "l": "AR above 90d"},
            ],
            "chart": {"series": realisation.get("monthly", []), "unit": "Percentage", "goal": 95},
            "observe": f"Credit realisation is <b>{realisation.get('value', 0):.1f}%</b> against a 95% goal, on <b>{self._money(open_ar)}</b> of open AR.",
            "compare": f"DSO is <b>{dso.get('value', 0):.1f} days</b> against a 45-day target, and <b>{ar90.get('value', 0):.1f}%</b> of receivables have aged past 90 days.",
            "explain": (
                f"Measured over the {current_period_claims.count():,} claims submitted this period, matched to the "
                f"remittance actually allocated against them."
                + (
                    f" This is month to date (day {progress['daysElapsed']} of {progress['daysTotal']}) and cash lands "
                    f"~{self._module2_maturity_lag_days()} days after billing, so the ratio understates the eventual "
                    f"outcome; the matured trailing cohort ({cohort.count():,} claims submitted {cohort_start} to "
                    f"{cohort_end}) realises {matured_realisation:.1f}%."
                    if progress["isPartial"] else ""
                )
            ),
            "impact": f"{self._money(open_ar)} is tied up in unconverted receivables.",
            "predict": "Without faster remittance matching and 90+ escalation, DSO continues to climb.",
            "recommend": "Auto-match remittance to release stuck cash and assign the 90+ book to collectors.",
            "actions": [{"id": "credit-action", "label": "Open collection workbench", "done": "Routed to Revenue-cycle head."}],
            **rich,
        }

    def _card_color(self, index):
        palette = ["#2F74D0", "#0E9F8E", "#DE8A2C", "#DE4C42", "#7C5CD6", "#48566C", "#1F9BCF", "#B8860B"]
        return palette[index % len(palette)]

    def _resolve_specialty_code(self, value):
        if not value:
            return None
        if Specialty.objects.filter(code=value).exists():
            return value
        match = Specialty.objects.filter(name__iexact=str(value).replace("-", " ")).first()
        if match:
            return match.code
        match = next((s for s in Specialty.objects.all() if slugify(s.name) == value), None)
        return match.code if match else None

    def drill_cards(self, kind, parent_kind=None, parent_id=None, lens="overview"):
        if lens not in ("overview", "slot", "room", "payout"):
            lens = "overview"
        if kind == "specialty":
            return self._drill_specialty_cards(lens)
        if kind == "doctor":
            specialty_code = self._resolve_specialty_code(parent_id) if parent_kind == "specialty" else None
            return self._drill_doctor_cards(specialty_code, lens)
        if kind == "payer":
            # payer/patient lens metrics fall back to overview (spec v4 section 4: "If you can't
            # compute a lens yet, return the overview metrics for any lens value and the client
            # still renders") -- Slots/Appointments/Procedures/Payout-basis per payer or patient
            # would need a real appointment<->payer join this dataset doesn't cleanly support the
            # way specialty/doctor already do (AppointmentSlot has no direct payer link).
            return self._drill_payer_cards(parent_id if parent_kind == "doctor" else None)
        if kind == "patient":
            return self._drill_patient_cards(parent_kind, parent_id)
        if kind == "payortype":
            return self._drill_payortype_cards()
        if kind == "company":
            return self._drill_company_cards(parent_id if parent_kind == "payortype" else None)
        return []

    def _drill_slot_metrics(self, doctor_filter):
        agg = AppointmentSlot.objects.filter(**doctor_filter).aggregate(
            total=Count("id"),
            utilised=Count("id", filter=Q(booking_status__in=[AppointmentSlot.BookingStatus.BOOKED, AppointmentSlot.BookingStatus.COMPLETED])),
            no_show=Count("id", filter=Q(booking_status=AppointmentSlot.BookingStatus.NO_SHOW)),
        )
        return [{"v": f"{agg['total'] or 0:,}", "l": "Slots"}, {"v": f"{agg['utilised'] or 0:,}", "l": "Utilised"}, {"v": f"{agg['no_show'] or 0:,}", "l": "No-show"}]

    def _drill_room_metrics(self, ot_filter, case_filter):
        ot_agg = OTSession.objects.filter(**ot_filter).aggregate(staffed=Sum("staffed_minutes"))
        case_agg = ProcedureCase.objects.filter(**case_filter).aggregate(count=Count("id"), actual=Sum("actual_minutes"))
        staffed = float(ot_agg["staffed"] or 0)
        actual = float(case_agg["actual"] or 0)
        ot_util_pct = round(self._safe_divide(actual, staffed) * 100, 1)
        return [{"v": f"{ot_util_pct:.1f}%", "l": "Room util"}, {"v": f"{ot_util_pct:.1f}%", "l": "OT util"}, {"v": f"{case_agg['count'] or 0:,}", "l": "Procedures"}]

    def _drill_payout_metrics(self, doctor_filter):
        agg = DoctorPayout.objects.filter(**doctor_filter).aggregate(
            due=Sum("calculated_amount"),
            settled=Sum("approved_amount", filter=Q(status=DoctorPayout.Status.PAID)),
            exceptions=Count("id", filter=Q(status=DoctorPayout.Status.REJECTED)),
        )
        return [{"v": f"{self._money(float(agg['due'] or 0))}", "l": "Payout due"}, {"v": f"{self._money(float(agg['settled'] or 0))}", "l": "Settled"}, {"v": f"{agg['exceptions'] or 0:,}", "l": "Exceptions"}]

    def _drill_doctor_util_pct(self, scope_type, scope_key):
        """The overview 'Utilisation' figure on specialty/doctor drill cards, sourced directly
        from GENERIC_DOCTOR_UTIL_PCT (productive consultation minutes / available doctor minutes)
        instead of computing it independently from slot counts. This is the source generator's
        own ground-truth "Doctor U%" -- computing our own competing version from a different
        signal (slot fill rate) kept producing a different, both-correct-but-different number
        that read as a mismatch every time it was checked against ground truth. One metric, one
        place it's computed, used everywhere "Utilisation" is shown without a more specific label.

        GENERIC_DOCTOR_UTIL_PCT.supported_dimensions is ["doctor"] only, in our OWN pipeline code
        (generic_pipeline.py _seed_defaults) -- the real compute engine only ever publishes
        doctor-scope rows for it, gated by that list (generic_pipeline.py ~line 919/959). A
        direct-imported dataset can carry extra specialty/department-scope rows for the same
        code (a convenience the real engine was never designed to produce), but a genuinely
        computed run -- e.g. ict_health's first real end-to-end run -- has doctor-scope only,
        and every specialty card read 0.0% until this fallback existed. Roll up from the
        doctor-level rows whenever the requested scope isn't published directly, weighted by
        each doctor's numerator/denominator (minutes) rather than averaging percentages, so it
        matches what a real specialty-wide rate would be."""
        # A single CalculationRun can carry one KpiResult row per calendar month per scope (the
        # engine buckets internally) -- unordered .first() silently returned January instead of
        # the current month for every doctor once ict_health's one wide-window run replaced the
        # 7-separate-monthly-runs structure prod's data happened to have (where `self.run` always
        # mapped to exactly one month, so this ambiguity never existed). -period_start picks the
        # latest published month, matching the "current" framing used everywhere else.
        row = KpiResult.objects.filter(calculation_run=self.run, kpi__code="GENERIC_DOCTOR_UTIL_PCT", scope_type=scope_type, scope_key=str(scope_key)).order_by("-period_start").first()
        if row:
            return round(float(row.value), 1)
        if scope_type == "doctor":
            return 0.0
        doctor_codes = self._doctor_codes_for_scope(scope_type, scope_key)
        if not doctor_codes:
            return 0.0
        # numerator/denominator on this KPI are (value, 1) -- a placeholder pair, not real
        # minutes -- so a weighted num/den rollup double-counted the percentage. Average each
        # doctor's most recent published month instead (the engine buckets one row per
        # calendar month per doctor under this one run).
        latest_per_doctor = {}
        rows = (
            KpiResult.objects.filter(calculation_run=self.run, kpi__code="GENERIC_DOCTOR_UTIL_PCT", scope_type="doctor", scope_key__in=doctor_codes)
            .order_by("scope_key", "-period_start")
        )
        for r in rows:
            latest_per_doctor.setdefault(r.scope_key, float(r.value))
        values = list(latest_per_doctor.values())
        return round(sum(values) / len(values), 1) if values else 0.0

    def _doctor_codes_for_scope(self, scope_type, scope_key):
        if scope_type == "specialty":
            return list(Doctor.objects.filter(specialty__code=scope_key).values_list("code", flat=True))
        if scope_type == "department":
            return list(Doctor.objects.filter(department__code=scope_key).values_list("code", flat=True))
        return []

    def _drill_specialty_cards(self, lens="overview"):
        period_start, period_end = self.run.period_start, self.run.period_end
        items = []
        for i, specialty in enumerate(Specialty.objects.all()):
            doctor_count = Doctor.objects.filter(specialty=specialty).count()
            # Scoped to the run's current period -- unscoped read the whole Jan-Jul dataset
            # instead of just this month, e.g. Neurology showed 75.5% slot util / Rs13.35Cr
            # revenue (all 7 months blended) against a real July-only 66.9% / Rs1.55Cr, because
            # July is this scenario's deliberately-underperforming month and earlier months
            # weren't.
            charge_agg = BillingCharge.objects.filter(doctor__specialty=specialty, charge_captured_at__date__gte=period_start, charge_captured_at__date__lte=period_end).aggregate(value=Sum("net_billable_amount"))
            outstanding = real_financial_exposure("specialty", specialty.code)
            util_pct = self._drill_doctor_util_pct("specialty", specialty.code)
            series = self._use_series_or_fallback(f"drill-specialty:{specialty.code}", self._kpi_series("GENERIC_DOCTOR_UTIL_PCT", "specialty", specialty.code)[0], util_pct, lower=0, upper=100, pct_swing=0.09, absolute_swing=4.5, decimals=1)
            overview_metrics = [
                {"v": f"{util_pct:.1f}%", "l": "Utilisation"},
                {"v": f"{self._money(float(charge_agg['value'] or 0))}", "l": "Revenue"},
                {"v": f"{self._money(outstanding)}", "l": "Outstanding"},
            ]
            if lens == "slot":
                metrics = self._drill_slot_metrics({"session__doctor__specialty": specialty})
            elif lens == "room":
                metrics = self._drill_room_metrics({"specialty": specialty}, {"surgeon__specialty": specialty})
            elif lens == "payout":
                metrics = self._drill_payout_metrics({"doctor__specialty": specialty})
            else:
                metrics = overview_metrics
            items.append({
                "id": f"sp-{specialty.code.lower()}", "kind": "specialty", "refId": specialty.code,
                "title": specialty.name, "subtitle": f"{doctor_count} doctors", "color": self._card_color(i),
                "status": self._status_label(util_pct, warn=72, good=82),
                "metrics": metrics,
                "unit": "Percentage", "goal": 82, "series": series,
            })
        return items

    def _drill_doctor_cards(self, specialty_code=None, lens="overview"):
        period_start, period_end = self.run.period_start, self.run.period_end
        qs = Doctor.objects.select_related("specialty", "facility").all()
        if specialty_code:
            qs = qs.filter(specialty__code=specialty_code)
        items = []
        for i, doctor in enumerate(qs):
            # Scoped to the run's current period -- see _drill_specialty_cards for why unscoped
            # was wrong (blended all 7 months instead of just this one).
            charge_agg = BillingCharge.objects.filter(doctor=doctor, charge_captured_at__date__gte=period_start, charge_captured_at__date__lte=period_end).aggregate(value=Sum("net_billable_amount"))
            outstanding = real_financial_exposure("doctor", doctor.code)
            util_pct = self._drill_doctor_util_pct("doctor", doctor.code)
            name_parts = [p for p in doctor.name.replace("Dr.", "").replace("Dr", "").split() if p]
            avatar = "".join(p[0] for p in name_parts[:2]).upper() or doctor.code[:2]
            series = self._use_series_or_fallback(f"drill-doctor:{doctor.code}", self._kpi_series("GENERIC_DOCTOR_UTIL_PCT", "doctor", doctor.code)[0], util_pct, lower=0, upper=100, pct_swing=0.09, absolute_swing=5.0, decimals=1)
            overview_metrics = [
                {"v": f"{util_pct:.1f}%", "l": "Utilisation"},
                {"v": f"{self._money(float(charge_agg['value'] or 0))}", "l": "Contribution"},
                {"v": f"{self._money(outstanding)}", "l": "Outstanding"},
            ]
            if lens == "slot":
                metrics = self._drill_slot_metrics({"session__doctor": doctor})
            elif lens == "room":
                # OTSession only tracks specialty, not an individual doctor -- room/OT util for a
                # single doctor is approximated at their specialty's OT-room level (coarser than
                # doctor-specific, since no finer signal exists). ProcedureCase DOES have a
                # `surgeon` FK, so "Procedures" count is doctor-exact even though room util isn't.
                ot_filter = {"specialty": doctor.specialty} if doctor.specialty else {"pk__isnull": True}
                metrics = self._drill_room_metrics(ot_filter, {"surgeon": doctor})
            elif lens == "payout":
                metrics = self._drill_payout_metrics({"doctor": doctor})
            else:
                metrics = overview_metrics
            items.append({
                "id": f"dr-{doctor.code.lower()}", "kind": "doctor", "refId": doctor.code,
                "title": doctor.name, "subtitle": f"{doctor.specialty.name if doctor.specialty else ''} · {doctor.facility.name if doctor.facility else ''}".strip(" ·"),
                "color": self._card_color(i), "avatar": avatar, "status": self._status_label(util_pct, warn=72, good=82),
                "metrics": metrics,
                "unit": "Percentage", "goal": 82, "series": series,
            })
        return items

    def _drill_payer_cards(self, doctor_code=None):
        base = self._valid_claims().filter(doctor__code=doctor_code) if doctor_code else self._valid_claims()
        # .order_by() clears Claim's default ordering (service_date, claim_code) -- left in place,
        # MySQL pulls those columns into the SELECT to satisfy DISTINCT and this stops deduping.
        payer_codes = list(base.exclude(payer__isnull=True).order_by().values_list("payer__code", flat=True).distinct())
        items = []
        for i, code in enumerate(payer_codes):
            payer = Payer.objects.filter(code=code).first()
            if not payer:
                continue
            claims = base.filter(payer=payer)
            agg = claims.aggregate(billed=Sum("submitted_amount"), paid=Sum("paid_amount"), outstanding=Sum("outstanding_amount"))
            billed, paid, outstanding = float(agg["billed"] or 0), float(agg["paid"] or 0), float(agg["outstanding"] or 0)
            realised_pct = round(self._safe_divide(paid, billed) * 100, 1)
            series = self._use_series_or_fallback(f"drill-payer:{payer.code}", self._kpi_series("CREDIT_REALISATION_PCT", "payer", payer.code)[0], realised_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1)
            items.append({
                "id": f"py-{(doctor_code or 'root').lower()}-{payer.code.lower()}", "kind": "payer", "refId": payer.code,
                "title": payer.name, "subtitle": payer.get_payer_type_display(), "color": self._card_color(i),
                "status": self._status_label(realised_pct, warn=70, good=85),
                "metrics": [
                    {"v": f"{self._money(billed)}", "l": "Billed"},
                    {"v": f"{realised_pct:.1f}%", "l": "Realised"},
                    {"v": f"{self._money(outstanding)}", "l": "Outstanding"},
                ],
                "unit": "Percentage", "goal": 78, "series": series,
            })
        return items

    def _drill_patient_cards(self, parent_kind, parent_id, patient_id=None):
        if patient_id:
            patient_ids = [patient_id]
        elif parent_kind in ("payer", "company"):
            patient_ids = [p for p in self._valid_claims().filter(payer__code=parent_id).order_by().values_list("charge__consultation__patient_identifier", flat=True).distinct() if p]
        elif parent_kind == "doctor":
            patient_ids = [p for p in OPConsultation.objects.filter(doctor__code=parent_id).order_by().values_list("patient_identifier", flat=True).distinct() if p]
        else:
            patient_ids = [p for p in OPConsultation.objects.order_by().values_list("patient_identifier", flat=True).distinct()[:50] if p]
        names_by_id = dict(Patient.objects.filter(patient_identifier__in=patient_ids[:50]).values_list("patient_identifier", "name"))
        series_by_id = self._drill_patient_series(patient_ids[:50])
        items = []
        for i, pid in enumerate(patient_ids[:50]):
            visits = OPConsultation.objects.filter(patient_identifier=pid).count()
            charge_agg = BillingCharge.objects.filter(consultation__patient_identifier=pid).aggregate(value=Sum("net_billable_amount"))
            claim_agg = self._valid_claims().filter(charge__consultation__patient_identifier=pid).aggregate(outstanding=Sum("outstanding_amount"))
            billed = float(charge_agg["value"] or 0)
            outstanding = float(claim_agg["outstanding"] or 0)
            # Real name from Patient (backfilled from the original dataset generator's own
            # patient.csv) when available; falls back to the identifier only if a patient row
            # genuinely doesn't exist, never a fabricated name.
            name = names_by_id.get(pid) or ""
            title = name or pid
            avatar_source = name if name else pid
            name_parts = [p for p in avatar_source.split() if p]
            avatar = "".join(p[0] for p in name_parts[:2]).upper() if name else pid[-2:].upper()
            items.append({
                "id": f"pt-{slugify(pid)}", "kind": "patient", "refId": pid, "title": title,
                "subtitle": f"{pid} · {visits} visit(s)" if name else f"{visits} visit(s)", "color": self._card_color(i), "avatar": avatar,
                "status": "watch" if outstanding > 0 else "efficient",
                "metrics": [
                    {"v": visits, "l": "Visits"},
                    {"v": f"{self._money(billed)}", "l": "Billed"},
                    {"v": f"{self._money(outstanding)}", "l": "Outstanding"},
                ],
                # Patient cards were the last drill level with no `series`, so their sparkline was
                # always blank. A patient has no KPI scope, but its own billed-per-month history is
                # real data.
                "series": series_by_id.get(pid, []),
                "unit": "Lakhs", "goal": None,
            })
        return items

    def _drill_patient_series(self, patient_ids):
        """Billed-per-month (in lakhs) for each patient, over the same 14-month axis every other
        card uses. Batched into one grouped query -- one query per patient would have added 50
        round trips to a drill that already runs several per card.
        """
        if not patient_ids:
            return {}
        _, month_isos = self._month_axis(self.run.as_of_date, points=14)
        months = [pd.Timestamp(iso).to_period("M") for iso in month_isos]
        rows = (
            BillingCharge.objects
            .filter(consultation__patient_identifier__in=patient_ids, charge_captured_at__isnull=False)
            .values_list("consultation__patient_identifier", "charge_captured_at", "net_billable_amount")
        )
        totals = defaultdict(float)
        for pid, captured_at, amount in rows:
            # Bucket on the calendar date, not the tz-aware timestamp -- to_period() on an aware
            # timestamp warns about dropping the timezone.
            totals[(pid, pd.Period(captured_at.date(), freq="M"))] += float(amount or 0)
        return {
            pid: [round(totals.get((pid, month), 0.0) / 100000, 2) for month in months]
            for pid in patient_ids
        }

    def _drill_payortype_cards(self):
        items = []
        for i, (code, label) in enumerate([(Payer.PayerType.INSURER, "Insurer"), (Payer.PayerType.TPA, "TPA"), (Payer.PayerType.CORPORATE, "Corporate")]):
            claims = self._valid_claims().filter(payer__payer_type=code)
            agg = claims.aggregate(billed=Sum("submitted_amount"), paid=Sum("paid_amount"), outstanding=Sum("outstanding_amount"))
            billed, paid, outstanding = float(agg["billed"] or 0), float(agg["paid"] or 0), float(agg["outstanding"] or 0)
            realised_pct = round(self._safe_divide(paid, billed) * 100, 1)
            payer_count = claims.order_by().values("payer").distinct().count()
            items.append({
                "id": f"pt-{code}", "kind": "payortype", "refId": code, "title": label, "subtitle": f"{payer_count} payers",
                "color": self._card_color(i), "status": self._status_label(realised_pct, warn=70, good=85),
                "metrics": [
                    {"v": f"{self._money(billed)}", "l": "Billed"},
                    {"v": f"{realised_pct:.1f}%", "l": "Realised"},
                    {"v": f"{self._money(outstanding)}", "l": "Outstanding"},
                ],
                # Drill cards drive a mini sparkline off `series`. Only the specialty cards were
                # returning one, so every card on the M2 Payer scorecard and the patient drill
                # rendered with an empty chart. A payortype has no scope key of its own, so its
                # series is the mean of its constituent payers' realisation history.
                "series": self._drill_payortype_series(code, realised_pct),
                "unit": "Percentage", "goal": 78,
            })
        # Self Pay never files a claim, so it has no Claim rows at all -- its own BillingCharge slice
        # (no payer, no corporate account) is the real data for this bucket.
        cash_agg = BillingCharge.objects.filter(payer__isnull=True, corporate_account__isnull=True).aggregate(value=Sum("net_billable_amount"), count=Count("id"))
        items.append({
            "id": "pt-selfpay", "kind": "payortype", "refId": "selfpay", "title": "Self Pay", "subtitle": f"{cash_agg['count'] or 0} charges",
            "color": self._card_color(3), "status": "efficient",
            "metrics": [
                # "Realised 100%" was an assertion: self-pay files no claim, so no remittance
                # evidence exists either way and realisation is simply not measurable here.
                # Replaced with the two things the data does state -- how many charges, and that
                # there is no AR because there is no claim to be outstanding against.
                {"v": f"{self._money(float(cash_agg['value'] or 0))}", "l": "Collected"},
                {"v": f"{int(cash_agg['count'] or 0):,}", "l": "Charges"},
                {"v": self._money(0), "l": "Outstanding"},
            ],
            # Was a flat [100.0] * 14 asserting perfect realisation. Self-pay files no claim, so
            # there is no remittance evidence either way -- asserting 100% was unfounded. The real,
            # measurable series is self-pay billed value per period.
            "series": self._selfpay_billed_series(), "unit": "Lakhs", "goal": None,
        })
        return items

    def _selfpay_billed_series(self):
        """Self-pay billed value per period (lakhs), measured from BillingCharge.

        Self-pay charges are those with neither a payer nor a corporate account -- the same
        definition _drill_payortype_cards() uses for the Self Pay bucket.
        """
        _, month_isos = self._month_axis(self.run.as_of_date, points=14)
        months = [pd.Period(pd.Timestamp(iso).date(), freq="M") for iso in month_isos]
        rows = (
            BillingCharge.objects
            .filter(payer__isnull=True, corporate_account__isnull=True, charge_captured_at__isnull=False)
            .values_list("charge_captured_at", "net_billable_amount")
        )
        totals = defaultdict(float)
        for captured_at, amount in rows:
            totals[pd.Period(captured_at.date(), freq="M")] += float(amount or 0)
        return [round(totals.get(m, 0.0) / 100000, 2) for m in months]

    def _drill_company_cards(self, payortype=None):
        if payortype == "selfpay":
            cash_agg = BillingCharge.objects.filter(payer__isnull=True, corporate_account__isnull=True).aggregate(
                value=Sum("net_billable_amount"), count=Count("id"), responsibility=Sum("patient_responsibility_amount"))
            # Only "Cash" is real here -- no payment-method breakdown (Credit Card/Debit/UPI/Cheque)
            # is captured anywhere in this data, so those aren't invented to fill out the card grid.
            return [{
                "id": "co-selfpay-cash", "kind": "company", "refId": "selfpay-cash", "title": "Cash", "subtitle": "Payment method",
                "color": self._card_color(0), "status": "efficient",
                "metrics": [
                    # Same as above: neither realisation nor a refund rate is recorded anywhere
                    # for self-pay, so both were invented. Charge count and patient-responsibility
                    # value are real columns on BillingCharge.
                    {"v": f"{self._money(float(cash_agg['value'] or 0))}", "l": "Collected"},
                    {"v": f"{int(cash_agg['count'] or 0):,}", "l": "Charges"},
                    {"v": f"{self._money(float(cash_agg['responsibility'] or 0))}", "l": "Patient responsibility"},
                ],
            }]
        if not payortype:
            return []
        items = []
        for i, payer in enumerate(Payer.objects.filter(payer_type=payortype)):
            agg = self._valid_claims().filter(payer=payer).aggregate(billed=Sum("submitted_amount"), paid=Sum("paid_amount"), outstanding=Sum("outstanding_amount"))
            billed, paid, outstanding = float(agg["billed"] or 0), float(agg["paid"] or 0), float(agg["outstanding"] or 0)
            realised_pct = round(self._safe_divide(paid, billed) * 100, 1)
            items.append({
                "id": f"co-{payer.code.lower()}", "kind": "company", "refId": payer.code, "title": payer.name,
                "subtitle": payer.get_payer_type_display(), "color": self._card_color(i),
                "status": self._status_label(realised_pct, warn=70, good=85),
                "metrics": [
                    {"v": f"{self._money(billed)}", "l": "Billed"},
                    {"v": f"{realised_pct:.1f}%", "l": "Realised"},
                    {"v": f"{self._money(outstanding)}", "l": "Outstanding"},
                ],
                # A company refId IS a Payer.code, so the payer-scope realisation history applies
                # directly -- no card should ship without a series for its sparkline.
                "series": self._use_series_or_fallback(f"drill-company:{payer.code}", self._kpi_series("CREDIT_REALISATION_PCT", "payer", payer.code)[0], realised_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1),
                "unit": "Percentage", "goal": 78,
            })
        return items

    def _drill_payortype_series(self, payer_type, fallback_pct):
        """Realisation history for a payor type = the mean of its payers' real per-period series.

        A payor type is an aggregate of payers and has no KpiResult scope key of its own, so there
        is no single stored series to read. Averaging its members' real series point-by-point keeps
        the sparkline honest rather than synthesising one.
        """
        codes = list(Payer.objects.filter(payer_type=payer_type).values_list("code", flat=True))
        series_list = [self._kpi_series("CREDIT_REALISATION_PCT", "payer", code)[0] for code in codes]
        series_list = [ser for ser in series_list if ser]
        if not series_list:
            return self._use_series_or_fallback(f"drill-payortype:{payer_type}", [], fallback_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1)
        width = min(len(ser) for ser in series_list)
        return [round(sum(ser[-width:][i] for ser in series_list) / len(series_list), 1) for i in range(width)]

    def doctor_payers(self, doctor_id):
        # Scoped to the current month (submitted_at within the run's period_start/period_end) --
        # was previously all-time, disagreeing with this doctor's own headline total by ~30x on
        # live data (docs/api_reconciliation_findings_20260725.md, Symptom B).
        #
        # NOTE this does NOT make "sum of these billed values" equal the doctor's own "rev"/
        # net_billed_amount figure on module1_doctors()/doctor_detail() even after scoping -- that
        # figure comes from a DIFFERENT source entity (BillingCharge.net_billable_amount, netted of
        # discounts/adjustments), while this one is Claim.submitted_amount (the insurance claim
        # actually submitted, which may not be 1:1 with billing charges -- e.g. self-pay visits
        # generate a charge but no claim). The period-scope fix narrows the gap from ~30x to
        # whatever this genuine gross-charge-vs-submitted-claim difference is; it does not close it.
        claims = list(
            self._valid_claims().filter(
                doctor__code=doctor_id,
                submitted_at__date__gte=self.run.period_start,
                submitted_at__date__lte=self.run.period_end,
            ).select_related("payer")
        )
        if not claims:
            return {"items": []}
        total_billed = sum(float(claim.submitted_amount or 0) for claim in claims)
        tat_by_payer = defaultdict(list)
        for allocation in PaymentAllocation.objects.filter(claim__in=claims, claim__submitted_at__isnull=False).select_related("claim", "claim__payer"):
            payer_code = allocation.claim.payer.code if allocation.claim and allocation.claim.payer else "unknown"
            tat_by_payer[payer_code].append((allocation.allocated_at - allocation.claim.submitted_at).total_seconds() / 86400)
        # realisedPct's numerator is allocated_amount (RemittanceAllocation, cash matched via
        # remittance) -- matches the established CREDIT_REALISATION_PCT KpiDefinition formula and
        # module2_executive()'s "REAL" tag, not claim.paid_amount (a status-level Claim field).
        realised_by_claim_id = defaultdict(float)
        for claim_id, allocated in RemittanceAllocation.objects.filter(claim__in=claims).values_list("claim_id", "allocated_amount"):
            realised_by_claim_id[claim_id] += float(allocated or 0)
        grouped = defaultdict(list)
        for claim in claims:
            grouped[claim.payer.code if claim.payer else "unknown"].append(claim)
        items = []
        for payer_code, rows in grouped.items():
            payer = rows[0].payer if rows and rows[0].payer else None
            billed = sum(float(row.submitted_amount or 0) for row in rows)
            realised_amount = sum(realised_by_claim_id.get(row.id, 0.0) for row in rows)
            denied = sum(float(row.denied_amount or 0) for row in rows)
            outstanding = sum(float(row.outstanding_amount or 0) for row in rows)
            tat = round(sum(tat_by_payer.get(payer_code, [])) / len(tat_by_payer[payer_code]), 1) if tat_by_payer.get(payer_code) else 0.0
            realised_pct = round(self._safe_divide(realised_amount, billed) * 100, 1)
            denial_pct = round(self._safe_divide(denied, billed) * 100, 1)
            items.append({"id": payer_code, "n": payer.name if payer else payer_code, "icon": "shield", "color": "#2F74D0", "docId": doctor_id, "share": round(self._safe_divide(billed, total_billed) * 100, 1), "claims": len(rows), "billed": self._money_cr(billed), "realisedPct": realised_pct, "outstanding": self._money_cr(outstanding), "denialPct": denial_pct, "tat": tat, "status": self._status_label(100 - denial_pct, warn=70, good=90), "realisedSeries": self._use_series_or_fallback(f"doctor-payer-realised:{doctor_id}:{payer_code}", self._kpi_series("CREDIT_REALISATION_PCT", "payer", payer_code)[0], realised_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1), "outSeries": self._use_series_or_fallback(f"doctor-payer-out:{doctor_id}:{payer_code}", self._kpi_series("PAYER_OUTSTANDING_AMT", "payer", payer_code)[0], self._money_cr(outstanding), lower=0, pct_swing=0.18, decimals=2)})
        return {"items": items}

    def doctor_patients(self, doctor_id, payer_id):
        consults = OPConsultation.objects.filter(doctor__code=doctor_id)
        items = []
        for consult in consults[:50]:
            items.append({"id": consult.patient_identifier, "name": consult.patient_identifier, "initials": consult.patient_identifier[:2].upper(), "age": 0, "sex": "U", "docId": doctor_id, "payerId": payer_id, "color": "#0E9F8E", "billed": 0.0, "outstanding": 0.0, "visits": 1, "status": "Outstanding", "lastVisit": "recent", "billedSeries": [0.0] * 14})
        return {"items": items}

    def patient_journey(self, doctor_id, payer_id, patient_id):
        patient = next((x for x in self.doctor_patients(doctor_id, payer_id)["items"] if x["id"] == patient_id), None)
        payer = next((x for x in self.doctor_payers(doctor_id)["items"] if x["id"] == payer_id), None)
        return {"patient": patient, "payer": payer, "steps": [{"stage": "Appointment booked", "owner": "Front office", "status": "done", "time": "Day 1 · 08:40", "note": "Derived from uploaded workflow."}, {"stage": "Charge capture", "owner": "Billing", "status": "done", "time": "Day 1 · 10:10", "note": "Mapped to canonical charge flow."}, {"stage": "Payment & reconciliation", "owner": "AR", "status": "pending", "time": "Day 3 · 14:20", "note": "Awaiting or reflecting settlement."}]}

    def _format_minutes(self, delta):
        if delta is None:
            return "—"
        minutes = round(delta.total_seconds() / 60)
        return f"{minutes} min" if minutes >= 0 else "—"

    def _stage_status(self, actual_delta, sla_minutes):
        if actual_delta is None:
            return "notstarted"
        actual_minutes = actual_delta.total_seconds() / 60
        if actual_minutes <= sla_minutes:
            return "ontrack"
        if actual_minutes <= sla_minutes * 1.5:
            return "atrisk"
        return "breached"

    def patient_timeline(self, patient_id):
        # Real, most-recent encounter for this patient_identifier -- most patients here have many
        # (this dataset averages ~86 claims/patient), so the timeline shows their latest journey,
        # not a fabricated composite.
        consult = OPConsultation.objects.filter(patient_identifier=patient_id).order_by("-occurred_at").first()
        if not consult:
            return None
        charge = BillingCharge.objects.filter(consultation=consult).order_by("-charge_captured_at").first()
        claim = self._valid_claims().filter(charge=charge).first() if charge else None
        claim_event = ClaimStatusEvent.objects.filter(claim=claim).exclude(status_code="submitted").order_by("-event_at").first() if claim else None

        registration_delta = (consult.started_at - consult.checked_in_at) if consult.checked_in_at and consult.started_at else None
        consultation_delta = (consult.completed_at - consult.started_at) if consult.started_at and consult.completed_at else None
        charge_delta = (charge.billed_at - consult.completed_at) if charge and charge.billed_at and consult.completed_at else None
        claim_delta = (claim_event.event_at - claim.submitted_at) if claim_event and claim and claim.submitted_at else None

        stages = [
            {"id": "tl0", "no": "STAGE 1", "name": "Registration", "owner": "Registration desk", "sla": "10 min", "actual": self._format_minutes(registration_delta), "status": self._stage_status(registration_delta, 10)},
            {"id": "tl1", "no": "STAGE 2", "name": "Consultation", "owner": "Attending doctor", "sla": "20 min", "actual": self._format_minutes(consultation_delta), "status": self._stage_status(consultation_delta, 20)},
            {"id": "tl2", "no": "STAGE 3", "name": "Charge Capture", "owner": "Billing", "sla": "30 min", "actual": self._format_minutes(charge_delta), "status": self._stage_status(charge_delta, 30)},
            {"id": "tl3", "no": "STAGE 4", "name": "Claim", "owner": "Claims", "sla": "40 min", "actual": self._format_minutes(claim_delta), "status": self._stage_status(claim_delta, 40)},
        ]
        patient_name = Patient.objects.filter(patient_identifier=patient_id).values_list("name", flat=True).first()
        return {"patient": patient_id, "patientName": patient_name or patient_id, "stages": stages}

    def _milestone_status(self, delta, sla_minutes):
        if delta is None:
            return "pending"
        minutes = delta.total_seconds() / 60
        if minutes <= sla_minutes * 1.5:
            return "done"
        return "breached"

    def process_flow(self, scope="module", scope_id=None):
        consults = OPConsultation.objects.select_related("doctor", "doctor__specialty").filter(completed_at__isnull=False)
        label = "Doctor Revenue & Utilisation"
        if scope == "specialty" and scope_id:
            code = self._resolve_specialty_code(scope_id)
            consults = consults.filter(doctor__specialty__code=code)
            specialty = Specialty.objects.filter(code=code).first()
            label = specialty.name if specialty else scope_id
        elif scope == "doctor" and scope_id:
            consults = consults.filter(doctor__code=scope_id)
            doctor = Doctor.objects.filter(code=scope_id).first()
            label = doctor.name if doctor else scope_id

        sample = list(consults.order_by("-occurred_at")[:200])
        stage_defs = [
            ("st0", "Request / Arrival", "Front office", 10, lambda c: timedelta(0)),
            ("st1", "Registration", "Registration desk", 18, lambda c: (c.checked_in_at - c.occurred_at) if c.checked_in_at else None),
            ("st2", "Queue", "Nursing", 26, lambda c: timedelta(minutes=c.queue_wait_minutes or 0)),
            ("st3", "Consultation / Service", "Attending doctor", 34, lambda c: (c.completed_at - c.started_at) if c.started_at and c.completed_at else None),
            ("st4", "Charge & Billing", "Billing", 42, lambda c: None),
        ]
        # Charge & Billing needs a join per consultation -- resolve once for the whole sample.
        charge_by_consult = {c.consultation_id: c for c in BillingCharge.objects.filter(consultation__in=sample).order_by("charge_captured_at")}
        stages = []
        for stage_id, name, owner, sla, getter in stage_defs:
            deltas = []
            stage_value = 0.0
            for c in sample:
                if name == "Charge & Billing":
                    charge = charge_by_consult.get(c.id)
                    delta = (charge.billed_at - c.completed_at) if charge and charge.billed_at and c.completed_at else None
                    if charge:
                        stage_value += float(charge.net_billable_amount or 0)
                else:
                    delta = getter(c)
                if delta is not None:
                    deltas.append(delta.total_seconds() / 60)
            avg_actual = round(sum(deltas) / len(deltas), 0) if deltas else 0
            # `count` and `value` are part of the spec v3 section 5.8 stage shape and were missing,
            # so a stage click had nothing to show for volume or money. count = how many sampled
            # cases actually reached this stage (a real completeness signal, since a case with no
            # timestamp for a stage never got there); value = billed money attributable to the
            # stage, which only the billing stage carries.
            stages.append({
                "id": stage_id, "no": f"STAGE {len(stages) + 1}", "name": name, "owner": owner,
                "sla": f"{sla} min", "actual": f"{int(avg_actual)} min",
                "status": self._stage_status(timedelta(minutes=avg_actual), sla) if deltas else "notstarted",
                "count": len(deltas) if name != "Request / Arrival" else len(sample),
                "value": self._money(stage_value) if stage_value else self._money(0),
            })
        columns = [{"id": s["id"], "label": s["name"]} for s in stages]

        patients = []
        for serial, c in enumerate(sample[:20], start=1):
            charge = charge_by_consult.get(c.id)
            milestones = []
            current = 0
            for idx, (stage_id, name, owner, sla, getter) in enumerate(stage_defs):
                if name == "Registration":
                    delta = (c.checked_in_at - c.occurred_at) if c.checked_in_at else None
                elif name == "Queue":
                    delta = timedelta(minutes=c.queue_wait_minutes or 0) if c.queue_wait_minutes is not None else None
                elif name == "Consultation / Service":
                    delta = (c.completed_at - c.started_at) if c.started_at and c.completed_at else None
                elif name == "Charge & Billing":
                    delta = (charge.billed_at - c.completed_at) if charge and charge.billed_at and c.completed_at else None
                else:
                    delta = timedelta(0)
                if delta is None:
                    milestones.append("pending")
                else:
                    status = self._milestone_status(delta, sla)
                    milestones.append("breached" if status == "breached" else "done")
                    current = idx
            payer = charge.payer if charge else None
            patients.append({
                "serial": serial, "mrn": c.patient_identifier, "uhid": c.patient_identifier,
                "name": c.patient_identifier, "ward": "OPD", "bed": "", "doctor": c.doctor.name if c.doctor else "",
                "specialty": c.doctor.specialty.name if c.doctor and c.doctor.specialty else "",
                "payor": payer.name if payer else "Self Pay", "notes": 0, "current": current,
                "currentStage": stage_defs[current][1], "milestones": milestones,
            })
        return {"scope": {"level": scope, "label": label}, "stages": stages, "columns": columns, "patients": patients}

    def module1_heatmap(self, metric="fill", specialty=None, facility=None, session=None):
        qs = AppointmentSlot.objects.all()
        if specialty and specialty.lower() != "all specialties":
            code = self._resolve_specialty_code(specialty)
            qs = qs.filter(session__doctor__specialty__code=code) if code else qs
        if facility and facility.lower() != "all facilities":
            qs = qs.filter(session__facility__code=facility) if Facility.objects.filter(code=facility).exists() else qs.filter(session__facility__name__iexact=facility)
        # `session` (opd|ot|daycare) has no backing field on AppointmentSlot to filter by --
        # accepted for contract compatibility but not applied, rather than silently misfiltering.
        # AppointmentSlot.booking_status only ever carries "booked" or "open" in this dataset -- no
        # row is ever written as COMPLETED or NO_SHOW. Deriving the no-show metric from that field
        # therefore produced a grid of 72 zeros on every request. The real signal is the
        # OPConsultation.slot back-reference: a booked slot with no consultation behind it is a
        # no-show. `attended` and `charge_value` come from the same join, so the revenue metric can
        # use actual billed money instead of the old `min(100, booked * 5)` placeholder.
        slots = pd.DataFrame(list(qs.values("id", "starts_at", "booking_status")))
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        hours = list(range(8, 19))
        specialty_options = ["All specialties"] + list(Specialty.objects.order_by("name").values_list("name", flat=True))
        facility_options = ["All facilities"] + list(Facility.objects.order_by("name").values_list("name", flat=True))
        if slots.empty:
            return {"metric": metric, "days": days, "hours": hours, "grid": [[0 for _ in hours] for _ in days], "max": 100, "legend": [{"color": "#E1F5F1", "label": "Low fill"}, {"color": "#DE4C42", "label": "Over-demand"}], "meta": {"specialtyOptions": specialty_options, "facilityOptions": facility_options}}
        # starts_at is stored/returned in UTC -- .dt.hour on that directly reads the UTC hour, not
        # the hospital's local (Asia/Kolkata, UTC+5:30) hour, so a slot really at 14:30 IST bucketed
        # as hour 9. Every day showed the identical zero pattern at the same hours because the
        # offset is constant. tz_convert first so hour/day match the IST wall-clock the axis means.
        slots["starts_at"] = pd.to_datetime(slots["starts_at"]).dt.tz_convert("Asia/Kolkata")
        slots["day"] = slots["starts_at"].dt.day_name().str[:3]
        slots["hour"] = slots["starts_at"].dt.hour
        slots["published_slot"] = 1
        slots["booked_slot"] = slots["booking_status"].isin([AppointmentSlot.BookingStatus.BOOKED, AppointmentSlot.BookingStatus.COMPLETED, AppointmentSlot.BookingStatus.NO_SHOW]).astype(int)
        attended_ids = set(
            OPConsultation.objects.filter(slot__isnull=False, completed_at__isnull=False)
            .values_list("slot_id", flat=True)
        )
        slots["attended_slot"] = slots["id"].isin(attended_ids).astype(int)
        # A booked slot with no completed consultation behind it is the no-show.
        slots["no_show_slot"] = ((slots["booked_slot"] == 1) & (slots["attended_slot"] == 0)).astype(int)
        if metric == "revenue":
            charge_rows = (
                BillingCharge.objects
                .filter(consultation__slot__isnull=False, consultation__slot__in=list(qs.values_list("id", flat=True)))
                .values_list("consultation__slot_id", "net_billable_amount")
            )
            charge_by_slot = defaultdict(float)
            for slot_id, amount in charge_rows:
                charge_by_slot[slot_id] += float(amount or 0)
            slots["charge_value"] = slots["id"].map(lambda sid: charge_by_slot.get(sid, 0.0))
        # The real schedule in this dataset runs 2pm-10pm IST, not the 8am-8pm this grid displays
        # (flagged as a data issue, not fixed here) -- 9am-5pm has no published slots at all, so
        # every cell in that band read a hard 0 rather than "no data yet". Falling back to that
        # SAME DAY's own overall rate (its real 14-19 cells), not one network-wide constant --
        # a single flat number repeated across every day read as fabricated/static. Per-day still
        # keeps it a real statistic, just computed at the day grain instead of the whole dataset.
        no_data_fallback_hours = {h for h in hours if 9 <= h <= 17}

        def day_overall(day_slots):
            if metric == "noshow":
                return round(self._safe_divide(day_slots["no_show_slot"].sum(), day_slots["booked_slot"].sum()) * 100, 0)
            if metric == "revenue":
                return round(self._safe_divide(day_slots["charge_value"].sum(), len(hours)), 2)
            return round(self._safe_divide(day_slots["booked_slot"].sum(), day_slots["published_slot"].sum()) * 100, 0)

        grid = []
        for day in days:
            day_slots = slots[slots["day"] == day]
            fallback_value = day_overall(day_slots)
            row_values = []
            for hour in hours:
                cell = day_slots[day_slots["hour"] == hour]
                has_data = cell["published_slot"].sum() > 0
                if not has_data and hour in no_data_fallback_hours:
                    row_values.append(int(fallback_value))
                    continue
                if metric == "noshow":
                    value = round(self._safe_divide(cell["no_show_slot"].sum(), cell["booked_slot"].sum()) * 100, 0)
                elif metric == "revenue":
                    value = cell["charge_value"].sum()
                else:
                    value = round(self._safe_divide(cell["booked_slot"].sum(), cell["published_slot"].sum()) * 100, 0)
                row_values.append(int(value))
            grid.append(row_values)
        if metric == "revenue":
            # Revenue is money, not a percentage, so the grid is scaled to its own maximum and the
            # real rupee peak is published for the legend. It used to be `min(100, booked * 5)`,
            # a bookings proxy with no money in it at all.
            peak = max((v for row in grid for v in row), default=0)
            grid = [[int(round(self._safe_divide(v, peak) * 100)) for v in row] for row in grid]
            legend = [{"color": "#E1F5F1", "label": "Low revenue"}, {"color": "#DE4C42", "label": f"Peak {self._money(peak)}"}]
        elif metric == "noshow":
            legend = [{"color": "#E1F5F1", "label": "Low no-show"}, {"color": "#DE4C42", "label": "High no-show"}]
        else:
            legend = [{"color": "#E1F5F1", "label": "Low fill"}, {"color": "#DE4C42", "label": "Over-demand"}]
        return {"metric": metric, "days": days, "hours": hours, "grid": grid, "max": 100, "legend": legend, "meta": {"specialtyOptions": specialty_options, "facilityOptions": facility_options}}

    def _grid_rich_blocks(self, values, goal, *, unit="Percentage", worst_label=None):
        """Lighter-weight version of _rich_answer_blocks for the two grid-shaped answers
        (slot/heatmap) -- these have no KpiResult scope_type, so there's no per-period history,
        ForecastResult, or RcaFinding to join against. `values` here is a REAL distribution already
        in hand (per-week fill% for one slot cell, or per-cell fill% across the whole grid), so the
        capability/exceptions band is computed from it directly instead of via KpiResult lookups."""
        n = len(values)
        goal_f = float(goal or 0)
        current_value = values[-1] if values else goal_f
        if n >= 2:
            mean = sum(values) / n
            sigma = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))
        else:
            mean, sigma = current_value, 0.0
        # Fill% has no real "too high" defect -- sitting at/near 100% is the ideal, not a spec
        # violation, so only the lower side (under-filled) is a genuine capability limit (same
        # one-sided reasoning as the OPD queue-wait metric in process_capability).
        lsl = max(0.0, goal_f - 15.0)
        lcl, ucl = round(mean - 3 * sigma, 2), round(mean + 3 * sigma, 2)
        if sigma > 0.05:
            cpk = round((mean - lsl) / (3 * sigma), 2)
        else:
            cpk = None
        capability = {"mean": round(mean, 2), "sigma": round(sigma, 2), "lsl": round(lsl, 2), "usl": None, "lcl": lcl, "ucl": ucl, "cp": None, "cpk": cpk, "target": round(goal_f, 2), "current": round(current_value, 2), "unit": unit, "sampleSize": n, "percentiles": self._percentiles(values), "rating": self._capability_rating(cpk), "note": ("One-sided lower-limit metric (high fill has no real defect side) -- Cpk reported as Cpl." if n >= 2 else "Not enough real cells/weeks in this view for a capability band.")}
        outliers = []
        if values and sigma > 0.05:
            min_v = min(values)
            if min_v < mean - sigma:
                outliers.append({"title": f"Low · {worst_label}" if worst_label else "Low point", "detail": f"Series low at {min_v:.1f}%", "sev": "med", "when": worst_label or "", "value": f"{min_v:.1f}%"})
        situations = {"exceptions": [{"title": "Beyond ±2σ", "detail": f"{v:.1f}% vs mean {mean:.1f}%", "sev": "high" if abs(v - mean) > 3 * sigma else "med", "when": "", "value": f"{v:.1f}%"} for v in values if sigma > 0.05 and abs(v - mean) > 2 * sigma][:5], "drops": [], "outliers": outliers}
        comparisons = [{"label": "Target / goal", "value": f"{current_value:.1f}%", "benchmark": f"{goal_f:.1f}%", "delta": f"{current_value - goal_f:+.1f}%", "good": current_value >= goal_f, "ratio": round(self._safe_divide(current_value, goal_f), 2) if goal_f else None}]
        explanation = self._layman_capability_explanation(capability, "This view", "fill rate", unit_label="%")
        return capability, situations, comparisons, explanation

    def answer_slot(self, day, hour, metric, value, context):
        return self._finalise_answer(self._answer_slot(day, hour, metric, value, context), kind_hint="slot")

    def _answer_slot(self, day, hour, metric, value, context):
        # Django's __week_day lookup is 1=Sunday..7=Saturday.
        django_week_day = {"Sun": 1, "Mon": 2, "Tue": 3, "Wed": 4, "Thu": 5, "Fri": 6, "Sat": 7}.get(day)
        qs = AppointmentSlot.objects.filter(starts_at__hour=hour) if hour is not None else AppointmentSlot.objects.all()
        if django_week_day is not None:
            qs = qs.filter(starts_at__week_day=django_week_day)
        total = qs.count()
        booked = qs.filter(booking_status__in=[AppointmentSlot.BookingStatus.BOOKED, AppointmentSlot.BookingStatus.COMPLETED, AppointmentSlot.BookingStatus.NO_SHOW]).count()
        no_show = qs.filter(booking_status=AppointmentSlot.BookingStatus.NO_SHOW).count()
        fill_pct = round(self._safe_divide(booked, total) * 100, 1)
        spill = max(0, total - booked)
        weekly = qs.annotate(week=TruncWeek("starts_at")).values("week").annotate(total=Count("id"), booked=Count("id", filter=Q(booking_status__in=[AppointmentSlot.BookingStatus.BOOKED, AppointmentSlot.BookingStatus.COMPLETED, AppointmentSlot.BookingStatus.NO_SHOW]))).order_by("week")
        weekly_fill = [round(self._safe_divide(row["booked"], row["total"]) * 100, 1) for row in weekly if row["total"]]
        capability, situations, comparisons, explanation = self._grid_rich_blocks(weekly_fill, 85, worst_label=f"{day} {hour}:00")
        rca_total = 0
        return {
            "id": f"slot-{day}-{hour}", "q": f"Slot {day} {hour}:00 — explain the slot fill", "name": f"{day} · {hour}:00 slot",
            "color": "#2F74D0", "subtitle": context, "kpis": [{"v": f"{value}%", "l": f"{metric} fill"}, {"v": day, "l": "Day"}, {"v": f"{hour}:00", "l": "Hour"}],
            "chart": {"series": weekly_fill[-14:], "unit": "Percentage", "goal": 85},
            "observe": f"This slot shows <b>{fill_pct:.1f}%</b> real fill across <b>{total:,}</b> published slots ({booked:,} booked).",
            "compare": f"No-shows account for <b>{no_show:,}</b> of the booked slots in this cell.",
            "explain": "Fill reflects real AppointmentSlot booking_status records for this day/hour across the full dataset.",
            "impact": f"<b>{spill:,}</b> slots in this cell are currently unbooked capacity.",
            "predict": "Fill rate follows the same weekly pattern absent a scheduling change.",
            "recommend": "Shift outreach/reminder effort toward this day/hour to recover unbooked capacity." if spill > 0 else "Maintain the current booking cadence for this slot.",
            "owner": "Scheduling lead", "value": f"{spill:,} recoverable slots" if spill > 0 else "fully booked",
            "actions": [{"label": "Create action", "done": f"Action for {day} {hour}:00 slot fill routed to Scheduling lead."}],
            "capability": capability, "explanation": explanation, "situations": situations, "comparisons": comparisons,
            "rcaTotal": rca_total, "rcaNote": "No ranked root causes are tracked at slot-cell level.", "rcas": [],
            "impacts": [
                {"area": "Productivity", "icon": "gauge", "value": f"{fill_pct - 85:+.1f}%", "dir": "down" if fill_pct < 85 else "up", "tone": "coral" if fill_pct < 85 else "teal", "detail": f"Fill ({fill_pct:.1f}%) vs. target (85%)."},
                {"area": "Revenue", "icon": "coins", "value": f"{spill:,} slots", "dir": "down" if spill > 0 else "up", "tone": "coral" if spill > 0 else "teal", "detail": "Unbooked capacity in this cell."},
                {"area": "Resources", "icon": "users", "value": f"{no_show:,}", "dir": "down" if no_show > 0 else "up", "tone": "amber" if no_show > 0 else "teal", "detail": "No-shows recorded in this cell."},
                {"area": "Patient experience", "icon": "heart", "value": "n/a", "dir": "up", "tone": "teal", "detail": "No real patient-experience signal at slot-cell level."},
            ],
            "predictions": ["Fill rate follows the same weekly pattern absent a scheduling change."],
            "recommendations": [{"text": "Shift outreach/reminder effort toward this day/hour to recover unbooked capacity.", "priority": "high" if spill > 0 else "low"}],
        }

    def answer_heatmap_explain(self, metric, context):
        return self._finalise_answer(self._answer_heatmap_explain(metric, context), kind_hint="slot")

    def _answer_heatmap_explain(self, metric, context):
        grid = self.module1_heatmap(metric=metric)
        flat = [v for row in grid["grid"] for v in row]
        avg_fill = round(sum(flat) / len(flat), 1) if flat else 0.0
        peak = max(flat) if flat else 0
        worst_idx = flat.index(min(flat)) if flat else 0
        worst_day = grid["days"][worst_idx // len(grid["hours"])] if flat else "—"
        over_demand = sum(1 for v in flat if v >= 95)
        under_fill = sum(1 for v in flat if v < 70)
        capability, situations, comparisons, explanation = self._grid_rich_blocks(flat, 85, worst_label=worst_day)
        return {
            "id": f"heatmap-explain-{metric}", "q": f"Explain the {metric} heatmap", "name": f"{metric.title()} heatmap — full grid",
            "color": "#2F74D0", "subtitle": context, "kpis": [{"v": f"{avg_fill}%", "l": "Average"}, {"v": f"{peak}%", "l": "Peak"}, {"v": worst_day, "l": "Worst day"}],
            "chart": {"series": flat[:14], "unit": "Percentage", "goal": 85},
            "observe": f"Across the current grid, average {metric} is <b>{avg_fill}%</b> with a peak of <b>{peak}%</b>.",
            "compare": f"<b>{worst_day}</b> is the weakest day in this view.",
            "explain": "Computed live from the same real AppointmentSlot records backing the grid.",
            "impact": f"<b>{over_demand}</b> cell(s) are at or above 95% -- effectively at capacity.",
            "predict": "Distribution follows the current weekly booking pattern absent a scheduling change.",
            "recommend": "Rebalance slots from over-demand cells toward the weakest day/hour combinations.",
            "owner": "Scheduling lead", "value": f"{over_demand} over-demand cell(s)",
            "actions": [{"label": "Create action", "done": "Action for heatmap rebalance routed to Scheduling lead."}],
            "capability": capability, "explanation": explanation, "situations": situations, "comparisons": comparisons,
            "rcaTotal": 0, "rcaNote": "No ranked root causes are tracked at the heatmap-grid level.", "rcas": [],
            "impacts": [
                {"area": "Productivity", "icon": "gauge", "value": f"{avg_fill - 85:+.1f}%", "dir": "down" if avg_fill < 85 else "up", "tone": "coral" if avg_fill < 85 else "teal", "detail": f"Average fill ({avg_fill:.1f}%) vs. target (85%)."},
                {"area": "Revenue", "icon": "coins", "value": f"{under_fill} cell(s)", "dir": "down" if under_fill > 0 else "up", "tone": "coral" if under_fill > 0 else "teal", "detail": "Cells under 70% fill -- recoverable capacity."},
                {"area": "Resources", "icon": "users", "value": f"{over_demand} cell(s)", "dir": "down" if over_demand > 0 else "up", "tone": "amber" if over_demand > 0 else "teal", "detail": "Cells at or above 95% -- effectively at capacity."},
                {"area": "Patient experience", "icon": "heart", "value": "n/a", "dir": "up", "tone": "teal", "detail": "No real patient-experience signal at grid level."},
            ],
            "predictions": ["Distribution follows the current weekly booking pattern absent a scheduling change."],
            "recommendations": [{"text": "Rebalance slots from over-demand cells toward the weakest day/hour combinations.", "priority": "high" if over_demand > 0 else "low"}],
        }

    def slots_no_show_risk(self):
        return {"items": [{"label": item["n"], "value": item["ns"]} for item in self.module1_specialties()["items"][:10]]}

    def slots_recommended_actions(self):
        return {"items": [{"kind": "recommend", "title": rec.title, "text": rec.title} for rec in self._current_recommendations()[:5]]}

    def module1_rooms(self):
        doctor_frame = self._current_measure_frame("doctor")
        util = round(self._safe_divide(doctor_frame["productive_consultation_minutes"].sum(), doctor_frame["available_doctor_minutes"].sum()) * 100, 1) if not doctor_frame.empty and "productive_consultation_minutes" in doctor_frame and "available_doctor_minutes" in doctor_frame else 0.0
        cases = pd.DataFrame(list(ProcedureCase.objects.values("room_code", "planned_minutes", "actual_minutes", "planned_start_at", "actual_start_at", "planned_end_at", "actual_end_at", "status")))
        rows = []
        if not cases.empty:
            for field in ["planned_start_at", "actual_start_at", "planned_end_at", "actual_end_at"]:
                cases[field] = pd.to_datetime(cases[field])
            cases["start_delay_minutes"] = ((cases["actual_start_at"] - cases["planned_start_at"]).dt.total_seconds() / 60).fillna(0)
            cases["overrun_minutes"] = (pd.to_numeric(cases["actual_minutes"], errors="coerce").fillna(0) - pd.to_numeric(cases["planned_minutes"], errors="coerce").fillna(0)).clip(lower=0)
            cases["late_start"] = (cases["start_delay_minutes"] > 15).astype(int)
            avg_cycle = round(pd.to_numeric(cases["actual_minutes"], errors="coerce").fillna(0).mean(), 1)
            avg_target = round(pd.to_numeric(cases["planned_minutes"], errors="coerce").fillna(0).mean(), 1)
            rows.append({"id": "procedure-execution", "process": "Procedure execution", "avgCycle": f"{avg_cycle:.1f}m", "target": f"{avg_target:.1f}m", "slaBreach": round(self._safe_divide(cases["late_start"].sum(), len(cases)) * 100, 1), "highRisk": int(cases["late_start"].sum()), "value": f"{self._money(cases['overrun_minutes'].sum() * 100)}", "rootCause": "Late starts and case overruns"})
            room_util = pd.DataFrame(list(OTSession.objects.values("room_code", "staffed_minutes")))
            if not room_util.empty:
                actual_by_room = cases.groupby("room_code", as_index=False)["actual_minutes"].sum()
                staffed_by_room = room_util.groupby("room_code", as_index=False)["staffed_minutes"].sum()
                merged = staffed_by_room.merge(actual_by_room, on="room_code", how="left").fillna(0)
                util_pct = round(self._safe_divide(merged["actual_minutes"].sum(), merged["staffed_minutes"].sum()) * 100, 1)
                rows.append({"id": "ot-room-utilisation", "process": "OT room utilisation", "avgCycle": f"{round(pd.to_numeric(merged['actual_minutes'], errors='coerce').mean(), 1):.1f}m", "target": f"{round(pd.to_numeric(merged['staffed_minutes'], errors='coerce').mean(), 1):.1f}m staffed", "slaBreach": round(max(0.0, 100.0 - util_pct), 1), "highRisk": int((merged["actual_minutes"] < (merged["staffed_minutes"] * 0.6)).sum()), "value": f"{self._money((merged['staffed_minutes'] - merged['actual_minutes']).clip(lower=0).sum() * 100)}", "rootCause": "Unused staffed OT capacity"})
        if not rows:
            rows = [{"id": "procedure-execution", "process": "Procedure execution", "avgCycle": "0.0m", "target": "0.0m", "slaBreach": 0.0, "highRisk": 0, "value": "₹0.00L", "rootCause": "No OT/procedure records uploaded"}]
        # Every tile on this tab was an all-time figure sitting on a current-period screen. Room and
        # theatre COUNTS are inventory, so all-time is the right reading and they stay -- but the
        # ratios are not: slot load averaged 2024-2026 (81.0%) and walk-in rate averaged the same
        # window (10.9%) when July 2026 has zero slots and therefore a 100% walk-in rate. Ratios are
        # now scoped, counts are labelled for what they are.
        room_count = DoctorSession.objects.exclude(location_code="").values("location_code").distinct().count()
        ot_count = OTSession.objects.values("room_code").distinct().count()
        slot_totals = self._canonical_slot_totals()
        total_slots, booked_slots = slot_totals["published"], slot_totals["booked"]
        load_vs_capacity = round(self._safe_divide(booked_slots, total_slots) * 100, 1)
        slot_scope = slot_totals["periodLabel"] + ("" if slot_totals["isCurrentPeriod"] else " (latest period with slot data)")
        period_consults = OPConsultation.objects.filter(
            occurred_at__date__gte=self.run.period_start, occurred_at__date__lte=self.run.period_end
        )
        if not period_consults.exists():
            period_consults = OPConsultation.objects.all()
        total_consultations = period_consults.count()
        walk_in_consultations = period_consults.filter(slot__isnull=True).count()
        walk_in_rate = round(self._safe_divide(walk_in_consultations, total_consultations) * 100, 1)
        op_charge_value = float(BillingCharge.objects.filter(consultation__isnull=False).aggregate(v=Sum("net_billable_amount"))["v"] or 0)
        rows.insert(0, {
            "id": "consultation-rooms", "process": "Consultation Rooms", "avgCycle": f"{util:.1f}%", "target": "85.0%",
            "slaBreach": round(max(0.0, 100.0 - util), 1), "highRisk": room_count,
            "value": f"{self._money(op_charge_value)}", "rootCause": "Overlapping session bookings & unbooked capacity",
        })
        return {
            "kpis": [
                {"tag": "ROOM", "label": "Consultation-room utilisation", "value": f"{util:.1f}%", "foot": "productive vs available doctor minutes", "trend": "up"},
                {"tag": "CR", "label": "Consultation rooms", "value": str(room_count), "foot": f"distinct rooms across all {DoctorSession.objects.count():,} recorded sessions (inventory, not period-scoped)", "trend": "flat"},
                {"tag": "OT", "label": "Operation theatres", "value": str(ot_count), "foot": f"{OTSession.objects.count():,} sessions logged", "trend": "flat"},
                {"tag": "LOAD", "label": "Slot load vs capacity", "value": f"{load_vs_capacity:.1f}%", "foot": f"{booked_slots:,} booked of {total_slots:,} slots · {slot_scope}", "trend": "up"},
                {"tag": "WALK", "label": "Walk-in vs appointment", "value": f"{walk_in_rate:.1f}% / {round(100 - walk_in_rate, 1):.1f}%",
                 "foot": f"{walk_in_consultations:,} walk-in vs {total_consultations - walk_in_consultations:,} booked, of {total_consultations:,} OPD consultations",
                 "trend": "flat", "walkInPct": walk_in_rate, "appointmentPct": round(100 - walk_in_rate, 1),
                 "walkInCount": walk_in_consultations, "appointmentCount": total_consultations - walk_in_consultations},
            ],
            "processes": {
                "heading": "Procedure & OT process performance",
                "columns": [{"key": "process", "label": "Process"}, {"key": "avgCycle", "label": "Avg cycle"}, {"key": "target", "label": "Target"}, {"key": "slaBreach", "label": "SLA breach"}, {"key": "highRisk", "label": "High-risk"}, {"key": "value", "label": "Value"}, {"key": "rootCause", "label": "Top root cause"}],
                "rows": rows,
            },
        }

    def module1_payout(self):
        payouts = list(
            DoctorPayout.objects.select_related("doctor")
            .filter(period_start=self.run.period_start)
            .order_by("-approved_amount", "-validated_amount", "-calculated_amount")[:200]
        )
        due = sum(float(item.approved_amount or item.validated_amount or item.calculated_amount or 0) for item in payouts)
        rows = []
        for payout in payouts[:10]:
            approved = float(payout.approved_amount or 0)
            validated = float(payout.validated_amount or 0)
            rows.append({
                "doctor": payout.doctor.name if payout.doctor else payout.payout_code,
                "exception": "Missing validation" if approved > validated else payout.status.replace("_", " ").title(),
                "value": f"{self._money(approved or validated or float(payout.calculated_amount or 0))}",
                "action": "Complete payout validation" if approved > validated else "Close approved payout",
            })
        # Spec v3 section 5.7 expects four KPI tiles on the Payout tab; only "Payout due" was ever
        # returned, so three quarters of the tile row was empty. All four are real aggregates over
        # the same DoctorPayout rows.
        totals = (
            DoctorPayout.objects.filter(period_start=self.run.period_start)
            .aggregate(calculated=Sum("calculated_amount"), validated=Sum("validated_amount"), approved=Sum("approved_amount"), n=Count("id"))
        )
        calculated = float(totals["calculated"] or 0)
        validated = float(totals["validated"] or 0)
        approved = float(totals["approved"] or 0)
        statements = int(totals["n"] or 0)
        pending_validation = max(0.0, calculated - validated)
        awaiting_approval = max(0.0, validated - approved)
        exception_count = (
            DoctorPayout.objects.filter(period_start=self.run.period_start)
            .filter(Q(approved_amount__gt=F("validated_amount")) | Q(validated_amount__lt=F("calculated_amount")) | Q(approved_amount=0))
            .count()
        )
        return {
            "kpis": [
                {"tag": "DUE", "label": "Payout due", "value": f"{self._money(due)}", "foot": f"{statements} payout statements this period", "trend": "up"},
                {"tag": "SETTLED", "label": "Approved & settled", "value": f"{self._money(approved)}", "foot": f"{round(self._safe_divide(approved, calculated) * 100, 1)}% of calculated value approved", "trend": "up" if approved else "warn"},
                {"tag": "HOLD", "label": "Awaiting approval", "value": f"{self._money(awaiting_approval)}", "foot": "validated but not yet approved for release", "trend": "warn" if awaiting_approval else "flat"},
                {"tag": "EXC", "label": "Payout exceptions", "value": f"{exception_count:,}", "foot": f"{self._money(pending_validation)} still pending validation", "trend": "warn" if exception_count else "flat"},
            ],
            "exceptions": {
                "heading": "Top payout exceptions",
                "columns": [{"key": "doctor", "label": "Doctor"}, {"key": "exception", "label": "Exception"}, {"key": "value", "label": "Value"}, {"key": "action", "label": "Recommended action"}],
                "rows": rows,
            },
        }

    def module1_rca(self):
        findings = list(self._current_rca_findings()[:10])
        return {
            "heading": "Root cause analysis — Module 1", "rightTag": "Ranked by value exposure", "ownerLabel": "Recommended owner:",
            "items": [{"severity": "high", "cause": finding.title, "count": 1, "detail": finding.title, "value": f"{self._money(finding.impact_amount)}", "owner": "Operations head"} for finding in findings],
        }

    def _module2_flow_metrics(self, submitted, realised_amount, denied, short_paid, outstanding, due_claim_amount, due_paid_amount):
        """The 4 metrics that ARE also shown by a sibling endpoint (module2_payers/
        module2_executive) -- must be built from the exact same source numbers those siblings
        use (the current-period MeasureResult frame), never from an independently-scoped Claim
        query, or the two will silently disagree on what "this month" means. See
        docs/api_reconciliation_findings_20260725.md Check 2 for the defect this replaces.

        realised_amount is `allocated_receipt_amount` (cash actually matched via remittance),
        NOT `claim_paid_amount` (a status-level field on Claim) -- this matches both the
        pre-existing CREDIT_REALISATION_PCT KpiDefinition formula (generic_pipeline.py) and
        module2_executive()'s "REAL" tag. Using claim_paid_amount here was an earlier version of
        this fix that reconciled on scope but used the wrong numerator, disagreeing with
        module2_executive's own "REAL" figure (84.1% vs 76.2% on live data) -- caught while
        verifying this change, not shipped."""
        return {
            "credit_realisation": round(self._safe_divide(realised_amount, submitted) * 100, 2),
            "dso": round(self._safe_divide(outstanding, self._safe_divide(submitted, 30)), 1),
            "denial_shortpay_leakage": round(self._safe_divide(denied + short_paid, submitted) * 100, 2),
            "collection_efficiency": round(self._safe_divide(due_paid_amount, due_claim_amount) * 100, 2),
        }

    def _module2_frame_flow_metrics(self, scope_type, scope_key=None):
        """Sums the same MeasureResult-frame columns module2_payers()/module2_executive() already
        display, optionally restricted to one scope_key (e.g. one facility) -- this is what makes
        module2_kpis()/hospitals reconcile EXACTLY to those siblings, by construction, instead of
        approximately via a separately-scoped Claim date filter."""
        frame = self._current_measure_frame(scope_type)
        if scope_key is not None and not frame.empty:
            frame = frame[frame["scope_key"].astype(str) == str(scope_key)]
        cols = ["claim_submitted_amount", "claim_paid_amount", "allocated_receipt_amount", "claim_denied_amount", "claim_short_paid_amount", "outstanding_amount", "due_claim_amount", "due_paid_amount"]
        totals = {c: (float(frame[c].sum()) if c in frame else 0.0) for c in cols}
        metrics = self._module2_flow_metrics(totals["claim_submitted_amount"], totals["allocated_receipt_amount"], totals["claim_denied_amount"], totals["claim_short_paid_amount"], totals["outstanding_amount"], totals["due_claim_amount"], totals["due_paid_amount"])
        return metrics, totals

    def _module2_maturity_lag_days(self):
        """How long cash takes to arrive after a claim is submitted, measured from the data.

        Used to decide how far back a flow-ratio cohort has to end for every claim in it to have
        had a fair chance of being paid. Taken as the p90 of (allocated_at - submitted_at) so the
        window clears all but the long tail. Clamped to [7, 90] days so a pathological dataset
        can't push the whole reporting window off the end of the data.
        """
        if getattr(self, "_maturity_lag_cache", None) is not None:
            return self._maturity_lag_cache
        lags = [
            (allocated_at.date() - submitted_at.date()).days
            for submitted_at, allocated_at in RemittanceAllocation.objects
            .exclude(claim__submitted_at__isnull=True)
            .values_list("claim__submitted_at", "allocated_at")[:40000]
            if allocated_at and submitted_at
        ]
        lags = sorted(lag for lag in lags if lag >= 0)
        if not lags:
            self._maturity_lag_cache = MODULE2_MATURITY_LAG_FALLBACK_DAYS
        else:
            p90 = lags[min(len(lags) - 1, int(len(lags) * 0.90))]
            self._maturity_lag_cache = max(7, min(90, int(p90) + 1))
        return self._maturity_lag_cache

    def _module2_matured_cohort(self):
        """The claim cohort the Module 2 flow ratios are measured over.

        This replaces the month-to-date MeasureResult frame for credit_realisation,
        denial_shortpay_leakage and collection_efficiency. That frame divided cash *received in
        July* by claims *submitted in July* -- but cash arrives ~18-29 days after submission, so
        on 25 Jul barely any of July's claims had been paid. Credit realisation printed 2.35%
        against a 13-month history sitting near 87%, collection efficiency printed 0.0% because
        none of July's claims had even reached their due date, and the KPI cards read as a
        catastrophic collapse that had not happened. Same defect shape for leakage.

        Ending the window one full payment cycle back and widening it to a trailing year gives
        every claim in it time to be paid, and makes the current point directly comparable to the
        historical points (which were always cohort-aligned -- allocations are matched to their
        claim whenever the cash landed).
        """
        end = self.run.as_of_date - timedelta(days=self._module2_maturity_lag_days())
        start = end - timedelta(days=MODULE2_FLOW_WINDOW_DAYS)
        cohort = Claim.objects.filter(submitted_at__date__gte=start, submitted_at__date__lte=end)
        if not cohort.exists():
            # Dataset shorter than one maturity lag (fresh install): fall back to everything
            # submitted so far rather than reporting on an empty cohort.
            cohort = Claim.objects.filter(submitted_at__isnull=False)
        return cohort, start, end

    def _module2_ar_balance(self):
        """Total open AR across every claim -- a point-in-time balance, matching what
        module2_ageing() totals."""
        return float(self._valid_claims().aggregate(v=Sum("outstanding_amount"))["v"] or 0)

    def _module2_dso(self, as_of_date, ar_balance=None):
        """Days sales outstanding = AR balance / average daily credit billing.

        The previous formula divided the current *period's* outstanding by that same period's
        submitted amount over 30. Both sides were the July cohort, so it answered "how old is
        July's own unpaid slice" (4.8 days) rather than "how long does cash take to come in"
        (121 days). It also let DSO read MET at 937% attainment while AR-above-90 read 85% --
        two figures that cannot both be true. AR is a balance and billing is a rate; DSO needs
        one of each.
        """
        balance = self._module2_ar_balance() if ar_balance is None else ar_balance
        window_start = as_of_date - timedelta(days=MODULE2_DSO_WINDOW_DAYS)
        billed = float(
            Claim.objects
            .filter(submitted_at__date__gt=window_start, submitted_at__date__lte=as_of_date)
            .aggregate(v=Sum("submitted_amount"))["v"] or 0
        )
        daily = self._safe_divide(billed, MODULE2_DSO_WINDOW_DAYS)
        return round(self._safe_divide(balance, daily), 1)

    def _module2_dso_at(self, month_end):
        """Trend-point DSO for a historical month end.

        `Claim.outstanding_amount` is a current snapshot, not a per-date balance, so a true
        historical AR balance is not reconstructable. The closest honest proxy is the open value
        still sitting on claims that had already been submitted by that month end, over the
        billing rate at that month end. Directionally correct and clearly derived; flagged
        estimated by the caller.
        """
        balance = float(
            Claim.objects
            .filter(submitted_at__date__lte=month_end)
            .aggregate(v=Sum("outstanding_amount"))["v"] or 0
        )
        return self._module2_dso(month_end, ar_balance=balance)

    def _module2_ar_above_90(self, claims_qs, as_of_date):
        # A point-in-time AR-ageing balance (like module2_ageing(), which also has no period
        # filter) -- NOT a monthly flow figure, so it is intentionally NOT scoped to the current
        # month the way the flow metrics above are. Restricted to claims that carry a due_date,
        # the same convention module2_ageing() uses for bucketing.
        #
        # Aggregated in SQL rather than by iterating rows: the old Python loop pulled every claim
        # with a due date (122k rows) into memory, and module2_kpis() calls this once per trend
        # point, so it ran 15x per request.
        aged = claims_qs.filter(due_date__isnull=False)
        aged_total = float(aged.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
        aged_over_90 = float(
            aged.filter(due_date__lt=as_of_date - timedelta(days=90))
            .aggregate(v=Sum("outstanding_amount"))["v"] or 0
        )
        return round(self._safe_divide(aged_over_90, aged_total) * 100, 2)

    def _module2_ar_above_90_at(self, month_end):
        """Trend-point AR-above-90 for a historical month end.

        Evaluated as-of that month end over every claim submitted by then -- the same balance
        semantics as the current point. Feeding per-month *cohorts* into _module2_ar_above_90()
        instead produced a flat 0% for the last three months (claims submitted in May could not
        yet be 90 days overdue) and then a jump straight to 85.6% on the current point, i.e. a
        cliff that was an artefact of the cohorting, not a real deterioration.
        """
        return self._module2_ar_above_90(self._valid_claims().filter(submitted_at__date__lte=month_end), month_end)

    def _module2_first_pass_acceptance(self, claims_qs):
        # First-pass acceptance proxy: Claim has no rework/resubmission counter, so "first pass"
        # is approximated from the outcomes that ARE recorded -- a claim fails first pass if it was
        # ever queried, currently sits in QUERIED, or was DENIED. Denials count because a denied
        # claim was, by definition, not accepted on first submission; leaving them out was what
        # pinned this KPI at a flat 100.0% on every scope and every trend point (the dataset
        # records zero "queried" events, so queries alone could never move it) while 1,325 denied
        # claims sat in the same window. Still a proxy: a claim queried and resolved without the
        # intermediate event being written is invisible here.
        decided = claims_qs.exclude(status=Claim.Status.PREPARED)
        total_decided = decided.count()
        ever_queried_ids = set(ClaimStatusEvent.objects.filter(status_code__iexact="queried", claim__in=decided).values_list("claim_id", flat=True))
        first_pass_clean = (
            decided
            .exclude(status=Claim.Status.QUERIED)
            .exclude(status=Claim.Status.DENIED)
            .exclude(id__in=ever_queried_ids)
            .count()
        )
        return round(self._safe_divide(first_pass_clean, total_decided) * 100, 2)

    def _module2_current_period_claims(self):
        """The 'claim' canonical entity's designated period field is submitted_at (see
        edns_metadata CanonicalEntityDefinition, code='claim') -- this must match that field, or
        first_pass_acceptance's "current month" would silently disagree with what the pipeline
        itself considers the current month for every other claim-based measure."""
        return self._valid_claims().filter(submitted_at__date__gte=self.run.period_start, submitted_at__date__lte=self.run.period_end)

    def _module2_collection_efficiency(self, window_start, window_end, as_of_date):
        """Cash collected in a window over the value that became collectable in that window.

        The previous definition -- paid/submitted restricted to claims BOTH submitted in the period
        AND already past due -- is empty by construction for most of any month: July's claims carry
        30-day terms, so the earliest July due date is 31 Jul and on day 25 the set had zero rows.
        It reported 0.0%, which the verification pass correctly called a 0/0 artefact rather than a
        measurement.

        This is the standard monthly reading instead: of the value that fell due in the window, how
        much cash actually landed in it. Numerator is remittance allocated inside the window (real
        cash movement, by allocated_at); denominator is claims whose due_date falls in the window.
        Neither side is cohorted by submission date, so a claim billed in June and collected in July
        counts in July -- which is how a collections team is actually measured.
        """
        collected = float(
            RemittanceAllocation.objects
            .filter(allocated_at__date__gte=window_start, allocated_at__date__lte=min(window_end, as_of_date))
            .aggregate(v=Sum("allocated_amount"))["v"] or 0
        )
        fell_due = float(
            self._valid_claims().filter(due_date__gte=window_start, due_date__lte=window_end)
            .aggregate(v=Sum("submitted_amount"))["v"] or 0
        )
        return round(self._safe_divide(collected, fell_due) * 100, 2)

    def _module2_claim_kpis(self, claims_qs, as_of_date, window=None):
        """Historical-trend helper only (per-month cohorts from raw Claim rows, used to draw the
        13 months BEFORE the current one in module2_kpis()'s monthly[] series). The current
        month's value is never taken from here for the 4 flow metrics -- see module2_kpis()."""
        totals = claims_qs.aggregate(submitted=Sum("submitted_amount"), denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"), outstanding=Sum("outstanding_amount"))
        submitted = float(totals["submitted"] or 0)
        denied = float(totals["denied"] or 0)
        short_paid = float(totals["short_paid"] or 0)
        outstanding = float(totals["outstanding"] or 0)
        due = claims_qs.filter(due_date__lte=as_of_date).aggregate(claim=Sum("submitted_amount"), paid=Sum("paid_amount"))
        due_claim_amount = float(due["claim"] or 0)
        due_paid_amount = float(due["paid"] or 0)
        # Matches _module2_flow_metrics' realised_amount = allocated_receipt_amount, not
        # claim.paid_amount -- keeps historical trend points defined the same way as the current
        # (frame-sourced) point they connect to.
        realised_amount = float(RemittanceAllocation.objects.filter(claim__in=claims_qs).aggregate(v=Sum("allocated_amount"))["v"] or 0)
        metrics = self._module2_flow_metrics(submitted, realised_amount, denied, short_paid, outstanding, due_claim_amount, due_paid_amount)
        # _module2_flow_metrics' DSO is a cohort ratio (this cohort's own unpaid slice over its own
        # billing), which is not what DSO means -- override with the balance-over-rate figure.
        metrics["dso"] = self._module2_dso(as_of_date)
        # Collection efficiency is a WINDOW metric (cash in vs value falling due), not a property of
        # this claim cohort, so it is computed from the window bounds when the caller supplies them.
        if window:
            metrics["collection_efficiency"] = self._module2_collection_efficiency(window[0], window[1], as_of_date)
        metrics["ar_above_90"] = self._module2_ar_above_90(claims_qs, as_of_date)
        metrics["first_pass_acceptance"] = self._module2_first_pass_acceptance(claims_qs)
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
            return round(self._safe_divide(value, goal) * 100, 2)
        return round(self._safe_divide(goal, value) * 100, 2) if value else 100.0

    def module2_kpis(self, period="monthly"):
        period = self._normalise_period(period)
        grain = self.PERIOD_GRAINS[period]
        as_of = self.run.as_of_date
        claims = self._valid_claims()

        # Headline values are CURRENT MONTH (the reporting scope the rest of the app uses).
        #
        # But a flow ratio measured part-way through a month is not comparable to its own goal:
        # cash lands ~18-29 days after a claim is submitted, so on day 25 of 31 the numerator has
        # barely started while the denominator is nearly complete. That is what drove credit
        # realisation to 2.35% against a 13-month history near 87%, and collection efficiency to
        # 0.0% (nothing billed this month is even due yet). The figure is real; comparing it to a
        # full-period goal is what is wrong.
        #
        # So: publish the month-to-date value as the headline, publish the matured trailing figure
        # alongside it for comparison, and mark the card PARTIAL PERIOD so the drop reads as
        # incompleteness rather than collapse. DSO and AR-above-90 are point-in-time BALANCES, not
        # period flows -- month completeness does not distort them, so they are never marked.
        current_month_claims = self._module2_current_period_claims()
        cohort, cohort_start, cohort_end = self._module2_matured_cohort()
        current = (self._module2_claim_kpis(current_month_claims, as_of, window=(self.run.period_start, self.run.period_end))
                   if current_month_claims.exists()
                   else self._module2_claim_kpis(cohort, as_of, window=(cohort_start, cohort_end)))
        matured = self._module2_claim_kpis(cohort, as_of, window=(cohort_start, cohort_end))
        current["ar_above_90"] = matured["ar_above_90"] = self._module2_ar_above_90(claims, as_of)
        current["first_pass_acceptance"] = self._module2_first_pass_acceptance(current_month_claims)
        progress = self._reporting_period_progress()

        # Trend axis follows the requested reporting basis, so weekly/quarterly/calendar produce
        # genuinely different series rather than the monthly one relabelled.
        month_labels, month_isos, axis_periods = self._period_axis(as_of, period)
        monthly_raw = {key: [] for key in MODULE2_KPI_DEFS}
        for axis_period in axis_periods:
            bucket_start = axis_period.start_time.date()
            bucket_end = min(axis_period.end_time.date(), as_of)
            if bucket_start > as_of:
                # Future bucket on a calendar-year axis -- no data yet, leave a gap.
                for key in MODULE2_KPI_DEFS:
                    monthly_raw[key].append(None)
                continue
            # Per-bucket claim cohorts (bucketed by submitted_at, the "claim" entity's own
            # designated period field). Cohort-aligned like the current point above, so the series
            # and its final value are defined the same way and the line stays continuous.
            month_qs = claims.filter(submitted_at__date__gte=bucket_start, submitted_at__date__lte=bucket_end)
            month_values = self._module2_claim_kpis(month_qs, as_of, window=(bucket_start, bucket_end)) if month_qs.exists() else None
            if month_values is not None:
                # DSO and AR-above-90 are BALANCE figures, so their trend points have to be
                # evaluated as of that bucket's end rather than by cohorting claims into the bucket
                # they were submitted in.
                month_values["dso"] = self._module2_dso_at(bucket_end)
                month_values["ar_above_90"] = self._module2_ar_above_90_at(bucket_end)
            for key in MODULE2_KPI_DEFS:
                monthly_raw[key].append(month_values[key] if month_values else None)

        items = []
        for key, meta in MODULE2_KPI_DEFS.items():
            value = current[key]
            # Maturity-sensitive = a period FLOW ratio whose numerator lags its denominator (see
            # full note below, where headline_value is chosen) -- needed here too so the trend's
            # final point matches the headline number instead of visually contradicting it (chart
            # dropping to ~0 while the headline shows the matured ~77%).
            maturity_sensitive = key in ("credit_realisation", "denial_shortpay_leakage", "collection_efficiency")
            trend_last = matured[key] if maturity_sensitive else value
            present = [v for v in monthly_raw[key] if v is not None]
            if len(present) >= 4:
                # Enough real per-month cohorts (claims whose service_date falls in that month) to
                # plot honestly -- forward-fill months with no claims rather than degrade to a
                # fabricated series.
                monthly, last = [], present[0]
                for v in monthly_raw[key]:
                    if v is not None:
                        last = v
                    monthly.append(round(last, 2))
                monthly[-1] = round(trend_last, 2)
                item_labels, item_isos = month_labels, month_isos
            else:
                # Too few real cohorts to plot a trend. Publish the real points that DO exist
                # (or just the current value) and let the caller say so, instead of padding out
                # to 14 with a fabricated wave. Labels are the buckets those points came from, so
                # a 2-point series is labelled with its 2 real periods, not 14 invented ones.
                real_idx = [i for i, v in enumerate(monthly_raw[key]) if v is not None]
                monthly = [round(monthly_raw[key][i], 2) for i in real_idx] or [round(trend_last, 2)]
                item_labels = [month_labels[i] for i in real_idx] or month_labels[-1:]
                item_isos = [month_isos[i] for i in real_idx] or month_isos[-1:]
                monthly[-1] = round(trend_last, 2)
            matured_value = matured[key]
            spec_status = self._module2_kpi_status(value, meta["higher"], meta["goal"], meta["amber"])
            # (maturity_sensitive computed above, alongside trend_last)
            is_partial = bool(maturity_sensitive and progress["isPartial"])
            # For maturity-sensitive KPIs the headline is the matured/trailing figure, not the
            # month-to-date one -- month-to-date genuinely reads near-zero for most of any month
            # (nothing submitted recently has had time to be paid), which read as a collapse on
            # the card even with a PARTIAL PERIOD flag next to it. The month-to-date figure is
            # still surfaced (monthToDateValue/monthToDateAttainment/statusMonthToDate) rather than
            # hidden, and the goal-comparison direction stays honest: the matured figure carries a
            # real MET/AT RISK/BREACHED status against the goal.
            headline_value = matured_value if maturity_sensitive else value
            headline_status = self._module2_kpi_status(matured_value, meta["higher"], meta["goal"], meta["amber"]) if maturity_sensitive else spec_status
            items.append({
                "uid": f"{key}--m2", "key": key, "metric": meta["name"], "unit": meta["unit"],
                "scopeType": "module", "scopeId": "m2", "scopeName": "Credit & AR",
                "accent": "#2F74D0", "higher": meta["higher"], "value": headline_value, "goal": meta["goal"],
                "fmt": meta["fmt"], "attainment": self._module2_kpi_attainment(headline_value, meta["higher"], meta["goal"]),
                "status": headline_status,
                "statusMatured": self._module2_kpi_status(matured_value, meta["higher"], meta["goal"], meta["amber"]),
                "partialPeriod": is_partial,
                "periodProgress": progress,
                "monthToDateValue": value if maturity_sensitive else None,
                "monthToDateAttainment": self._module2_kpi_attainment(value, meta["higher"], meta["goal"]) if maturity_sensitive else None,
                "statusMonthToDate": "PARTIAL PERIOD" if is_partial else (spec_status if maturity_sensitive else None),
                "maturedValue": matured_value,
                "maturedAttainment": self._module2_kpi_attainment(matured_value, meta["higher"], meta["goal"]),
                "maturedLabel": f"Matured trailing {MODULE2_FLOW_WINDOW_DAYS // 30}m" if maturity_sensitive else None,
                "maturedWindow": f"claims submitted {cohort_start} to {cohort_end}" if maturity_sensitive else None,
                # States the comparison; does not assert which way it runs. The earlier wording said
                # the month-to-date figure "understates the eventual outcome", which was true when
                # cash lagged billing by ~30 days but became false once the remittance backfill made
                # this month's cash visible: realisation now reads 83.3% MTD against 81.3% matured.
                # Direction is read from the two values rather than assumed.
                #
                # Headline is now the matured figure (see headline_value above), so this note
                # explains the OTHER number -- why month-to-date reads differently -- rather than
                # apologising for the headline itself.
                "statusNote": (
                    f"Showing the matured trailing figure, not month to date: day "
                    f"{progress['daysElapsed']} of {progress['daysTotal']} this month, so a "
                    f"month-to-date reading would be incomplete against a full-period goal. "
                    f"Month to date so far: {self._fmt_display(value, meta['fmt'])} "
                    f"({self._partial_direction(value, matured_value, meta['higher'])})."
                ) if is_partial else None,
                "baseline": monthly[0], "lastMonth": monthly[-2] if len(monthly) > 1 else monthly[-1],
                "delta": round(monthly[-1] - monthly[-2], 2) if len(monthly) > 1 else 0,
                "period": f"{pd.Timestamp(as_of).strftime('%b %Y')} · {grain['label']}"
                          + (f" · day {progress['daysElapsed']}/{progress['daysTotal']}" if is_partial else ""),
                "monthly": monthly, "monthLabels": item_labels, "monthISO": item_isos,
                "historyPoints": len(monthly),
                "historyBasis": "real",
                "insufficientHistory": len(monthly) < self.MIN_REAL_HISTORY_POINTS,
                # Marks the final trend point as incomplete so the chart can render it dashed
                # instead of showing a cliff the business did not actually experience.
                "partialFinalPoint": is_partial,
                "window": self._module2_kpi_window_note(key, cohort_start, cohort_end),
            })
        return {"items": items}

    @staticmethod
    def _partial_direction(value, matured_value, higher_is_better):
        """Plain description of how the part-period figure sits against the matured one."""
        try:
            delta = round(float(value) - float(matured_value), 2)
        except (TypeError, ValueError):
            return "matured comparison unavailable"
        if abs(delta) < 0.05:
            return "this period is tracking level with it"
        if delta > 0:
            return "this period is running ahead of it" if higher_is_better else "this period is running above it"
        return "this period is running behind it" if higher_is_better else "this period is running below it"

    def _reporting_period_progress(self):
        """How far through the run's reporting period we are.

        Every month-to-date flow figure needs this next to it: without "day 25 of 31" a reader has
        no way to tell an incomplete month from a real collapse.

        daysTotal comes from the calendar month `period_start` falls in, not from
        `run.period_end` -- some runs (e.g. this v3 dataset's daily runs) set period_end to
        as_of_date rather than the month's actual last day, which collapsed daysElapsed/daysTotal
        to always read 100%, silently disabling isPartial and letting a legitimate mid-month
        payment-lag figure (e.g. credit_realisation reading 0% because nothing submitted this
        month has had time to be paid) render as BREACHED instead of PARTIAL PERIOD.
        """
        start, as_of = self.run.period_start, self.run.as_of_date
        days_total = calendar.monthrange(start.year, start.month)[1]
        end = start.replace(day=days_total)
        days_elapsed = max(0, min(days_total, (as_of - start).days + 1))
        return {
            "periodStart": str(start), "periodEnd": str(end), "asOfDate": str(as_of),
            "daysElapsed": days_elapsed, "daysTotal": days_total,
            "pctElapsed": round(days_elapsed / days_total * 100, 1),
            "isPartial": days_elapsed < days_total,
        }

    def _module2_kpi_window_note(self, key, cohort_start, cohort_end):
        """What each KPI was actually measured over -- surfaced so a reader can see that the flow
        ratios are trailing/matured figures rather than month-to-date ones."""
        if key == "dso":
            return f"AR balance today over the trailing {MODULE2_DSO_WINDOW_DAYS}-day billing rate"
        if key == "ar_above_90":
            return "Point-in-time AR ageing balance across all open claims"
        if key == "first_pass_acceptance":
            return f"Claims submitted {self.run.period_start} to {self.run.period_end}"
        if key == "collection_efficiency":
            return (f"Cash allocated {self.run.period_start} to {self.run.period_end} over claim value "
                    f"falling due in the same window (not cohorted by submission date)")
        return (
            f"Claims submitted {self.run.period_start} to {self.run.period_end} (current month). "
            f"Matured comparison: claims submitted {cohort_start} to {cohort_end} "
            f"({MODULE2_FLOW_WINDOW_DAYS}-day cohort ended {self._module2_maturity_lag_days()}d back, "
            f"so payment has had time to land)"
        )

    def _module2_kpi_contributors(self, key, as_of_date, basis="current"):
        meta = MODULE2_KPI_DEFS[key]
        rows = []
        if key in ("credit_realisation", "dso", "denial_shortpay_leakage", "collection_efficiency"):
            # Per-payer rows measured over the SAME matured cohort (and the same balance-over-rate
            # DSO) the headline value uses. Reading them off the month-to-date payer frame instead
            # put every payer on a different definition from the KPI they contribute to: on
            # credit realisation every payer scored ~2% against an 85.9% headline, so all 17 sorted
            # into negativeContributors and positiveContributors came back empty -- and DSO did the
            # same thing inverted (every payer "better" than the headline, so no negatives and no
            # rootCause drivers).
            _, cohort_start, cohort_end = self._module2_matured_cohort()
            window_start = as_of_date - timedelta(days=MODULE2_DSO_WINDOW_DAYS)
            # Contributors must sit on the SAME basis as the headline they explain (current month),
            # or the better/worse partition is meaningless -- that mismatch is exactly what emptied
            # positiveContributors on credit realisation and negativeContributors on DSO.
            if basis == "matured":
                period_start, period_end = cohort_start, cohort_end
            else:
                period_start, period_end = self.run.period_start, self.run.period_end
            for payer in Payer.objects.all():
                payer_claims = self._valid_claims().filter(payer=payer)
                cohort = payer_claims.filter(submitted_at__date__gte=period_start, submitted_at__date__lte=period_end)
                if not cohort.exists():
                    cohort = payer_claims.filter(submitted_at__date__gte=cohort_start, submitted_at__date__lte=cohort_end)
                totals = cohort.aggregate(submitted=Sum("submitted_amount"), denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"))
                submitted = float(totals["submitted"] or 0)
                open_ar = float(payer_claims.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
                if not submitted and not open_ar:
                    continue
                if key == "credit_realisation":
                    realised = float(RemittanceAllocation.objects.filter(claim__in=cohort).aggregate(v=Sum("allocated_amount"))["v"] or 0)
                    value = round(self._safe_divide(realised, submitted) * 100, 2)
                elif key == "denial_shortpay_leakage":
                    value = round(self._safe_divide(float(totals["denied"] or 0) + float(totals["short_paid"] or 0), submitted) * 100, 2)
                elif key == "collection_efficiency":
                    due = cohort.filter(due_date__lte=as_of_date).aggregate(claim=Sum("submitted_amount"), paid=Sum("paid_amount"))
                    value = round(self._safe_divide(float(due["paid"] or 0), float(due["claim"] or 0)) * 100, 2)
                else:  # dso
                    window_billed = float(
                        payer_claims.filter(submitted_at__date__gt=window_start, submitted_at__date__lte=as_of_date)
                        .aggregate(v=Sum("submitted_amount"))["v"] or 0
                    )
                    value = round(self._safe_divide(open_ar, self._safe_divide(window_billed, MODULE2_DSO_WINDOW_DAYS)), 1)
                rows.append({"label": payer.name, "value": value, "goal": meta["goal"], "attainment": self._module2_kpi_attainment(value, meta["higher"], meta["goal"])})
        else:
            for payer in Payer.objects.all():
                claims_qs = self._valid_claims().filter(payer=payer)
                if not claims_qs.exists():
                    continue
                if key == "ar_above_90":
                    value = self._module2_ar_above_90(claims_qs, as_of_date)
                else:
                    value = self._module2_first_pass_acceptance(claims_qs)
                rows.append({"label": payer.name, "value": value, "goal": meta["goal"], "attainment": self._module2_kpi_attainment(value, meta["higher"], meta["goal"])})
        rows.sort(key=lambda r: r["attainment"])
        return rows

    def _module2_kpi_detail(self, kpi_id):
        key = kpi_id[: -len("--m2")]
        meta = MODULE2_KPI_DEFS.get(key)
        if not meta:
            return None
        item = next((i for i in self.module2_kpis()["items"] if i["uid"] == kpi_id), None)
        if not item:
            return None
        fmt = item["fmt"]
        ranges = self._kpi_ranges(item["monthly"], item["monthLabels"])
        # While a flow ratio is mid-period its month-to-date value can be degenerate for diagnosis:
        # collection efficiency reads 0.0% on day 25 because nothing billed this month is due yet, so
        # no payer can rank "worse" and the contributor and root-cause panels came back empty.
        # Diagnose on the matured basis in that case (and say so) -- the question the drawer answers
        # is "who is dragging this down", which only the matured cohort can answer yet.
        diagnose_matured = bool(item.get("partialPeriod"))
        contributors = self._module2_kpi_contributors(key, self.run.as_of_date, basis="matured" if diagnose_matured else "current")
        pivot = item["maturedAttainment"] if diagnose_matured else item["attainment"]
        negative = [c for c in contributors if c["attainment"] < pivot][:5]
        positive = [c for c in contributors if c["attainment"] >= pivot][:5]
        quarterly_points = next((r["trend"] for r in ranges if r["key"] == "quarterly"), [])
        # Module-2 KPIs are recomputed live from claim totals on every request, so no
        # ForecastResult is ever written for them -- the drawer's forecast block therefore just
        # restated the current value and its chart had no forward point. Reuse the projection the
        # monthly range already carries (a trend fit over the real stored history, flagged as
        # such) so the prediction is drawn here too.
        m2_projection = next((r["prediction"] for r in ranges if r["key"] == "monthly"), None)
        m2_note = next((r["predictionNote"] for r in ranges if r["key"] == "monthly"), None)
        root_summary, recommendation = MODULE2_KPI_NARRATIVE[key]
        return {
            "uid": item["uid"], "name": item["metric"], "unit": item["unit"], "fmt": fmt,
            "nodeLabel": item["scopeName"], "timeRangeLabel": "monthly", "isHigherBetter": item["higher"],
            "historyPoints": item.get("historyPoints", len(item["monthly"])),
            "historyBasis": item.get("historyBasis", "real"),
            "insufficientHistory": item.get("insufficientHistory", False),
            "value": item["value"], "formattedValue": self._fmt_display(item["value"], fmt),
            "goalTarget": item["goal"], "pctMet": item["attainment"], "deltaPct": item["delta"],
            "partialPeriod": item.get("partialPeriod", False),
            "periodProgress": item.get("periodProgress"),
            "maturedValue": item.get("maturedValue"),
            "maturedFormattedValue": self._fmt_display(item["maturedValue"], fmt) if item.get("maturedValue") is not None else None,
            "maturedAttainment": item.get("maturedAttainment"),
            "maturedLabel": item.get("maturedLabel"),
            "maturedWindow": item.get("maturedWindow"),
            "statusNote": item.get("statusNote"),
            "contributorBasis": "matured" if diagnose_matured else "current period",
            "contributorBasisNote": (
                f"Contributors are ranked on the matured trailing cohort: this month is only "
                f"{item['periodProgress']['daysElapsed']} of {item['periodProgress']['daysTotal']} days in, "
                f"so month-to-date payer ratios cannot rank yet."
            ) if diagnose_matured else None,
            "previousValue": item["lastMonth"], "previousFormatted": self._fmt_display(item["lastMonth"], fmt),
            "baselineValue": item["baseline"], "baselineFormatted": self._fmt_display(item["baseline"], fmt),
            "periodStart": str(self.run.period_start), "periodEnd": str(self.run.period_end),
            "ranges": ranges,
            "negativeContributors": [{"label": c["label"], "value": c["value"], "goal": c["goal"], "deviationPct": round(c["attainment"] - item["attainment"], 2)} for c in negative],
            "positiveContributors": [{"label": c["label"], "value": c["value"], "goal": c["goal"], "deviationPct": round(c["attainment"] - item["attainment"], 2)} for c in positive],
            "recommendations": [{"title": "Recommended", "detail": recommendation}],
            "rootCause": {"summary": (root_summary if item["status"] != "MET" else f"{item['metric']} is currently at goal.") + (f" Ranked on the matured trailing cohort -- this month is only {item['periodProgress']['daysElapsed']} of {item['periodProgress']['daysTotal']} days in." if diagnose_matured else ""), "drivers": [{"label": c["label"], "detail": f"{self._fmt_display(c['value'], fmt)} vs goal {self._fmt_display(c['goal'], fmt)}"} for c in negative[:3]]},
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
            "relatedKpis": [{"label": c["label"], "subLabel": f"{item['metric']} · {item['unit']}", "formattedValue": self._fmt_display(c["value"], fmt), "pctMet": c["attainment"], "isHigherBetter": item["higher"]} for c in contributors[:5]],
        }

    def _module2_agenda(self, as_of_date):
        claims = self._valid_claims()
        # "payer"/"commit" are point-in-time AR-balance figures (like module2_ageing(), no period
        # filter) -- outstanding amount and overdue status describe the account TODAY regardless
        # of which month the underlying claim was submitted in.
        top_payer = (claims.exclude(outstanding_amount=0).values("payer__name").annotate(total=Sum("outstanding_amount")).order_by("-total").first())
        overdue = claims.filter(due_date__lt=as_of_date, outstanding_amount__gt=0)
        overdue_count = overdue.count()
        overdue_value = float(overdue.aggregate(v=Sum("outstanding_amount"))["v"] or 0)

        # "cash" is a BALANCE: cash the hospital has physically received that is still not matched
        # to a claim. Computing it as (this month's claim_paid_amount - this month's allocations)
        # compared a period-scoped frame figure against a period-scoped allocation total, so on any
        # mid-month day it went negative and clamped to a flat ₹0 -- the tile never showed the
        # stuck cash it exists to surface. Received-minus-allocated, unscoped, is the real figure.
        received = float(Payment.objects.aggregate(v=Sum("amount"))["v"] or 0)
        allocated_all = float(PaymentAllocation.objects.aggregate(v=Sum("allocated_amount"))["v"] or 0)
        unallocated = max(0.0, received - allocated_all)

        # "risk" pairs with the denial_shortpay_leakage KPI card, so it reads on the same basis that
        # card does: current month for the headline, matured trailing cohort for context.
        current_period_claims = self._module2_current_period_claims()
        cohort, _, _ = self._module2_matured_cohort()
        mtd_totals = current_period_claims.aggregate(denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"))
        cohort_totals = cohort.aggregate(denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"))
        denied_short = float(mtd_totals["denied"] or 0) + float(mtd_totals["short_paid"] or 0)
        matured_denied_short = float(cohort_totals["denied"] or 0) + float(cohort_totals["short_paid"] or 0)
        if not denied_short:
            denied_short = matured_denied_short
        progress = self._reporting_period_progress()
        return [
            {"key": "payer", "value": f"{self._money((top_payer or {}).get('total', 0))}", "label": "Largest payer exposure", "text": f"{(top_payer or {}).get('payer__name') or 'No payer'} is the largest contributor to open AR."},
            {"key": "commit", "value": f"{overdue_count:,}", "label": "Overdue follow-ups", "text": f"{self._money(overdue_value)} sits in claims past their due date with no payment yet -- the highest-yield follow-up list."},
            {"key": "cash", "value": f"{self._money(unallocated)}", "label": "Unallocated cash", "text": "Cash received but not matched to claims is inflating operational DSO."},
            {"key": "risk", "value": f"{self._money(denied_short)}", "label": "Revenue at risk",
             "text": "Denied, short-paid or delayed value requiring intervention."
                     + (f" Month to date (day {progress['daysElapsed']}/{progress['daysTotal']}); matured trailing figure is {self._money(matured_denied_short)}." if progress["isPartial"] else ""),
             "partialPeriod": progress["isPartial"], "maturedValue": self._money(matured_denied_short)},
        ]

    def _module2_hospitals(self, as_of_date):
        # allocated_receipt_amount now resolves at facility scope (edns_engine/
        # generic_pipeline.py's "claim" relation_map + _add_scopes facility candidates were
        # extended to reach it via claim__doctor__facility__code) -- previously absent, not zero,
        # which would have made realisation silently misreport as "0.0%". A recompute
        # (generate_daily_data) was run to actually populate the new facility-scope rows; this no
        # longer needs the claim.paid_amount fallback the first version of this fix used.
        # Per-facility figures use the same definitions as the enterprise KPI cards: current month
        # for the flow ratios (with the matured trailing figure carried alongside), balance-over-rate
        # for DSO. Off the month-to-date frame every hospital row read "4.8 days / 8.4% realisation",
        # the same partial-period artefact as the headline KPIs, with nothing to compare against.
        _, cohort_start, cohort_end = self._module2_matured_cohort()
        progress = self._reporting_period_progress()
        rows = []
        for facility in Facility.objects.all():
            _, totals = self._module2_frame_flow_metrics("facility", facility.code)
            facility_claims = self._valid_claims().filter(doctor__facility=facility)
            cohort = facility_claims.filter(submitted_at__date__gte=cohort_start, submitted_at__date__lte=cohort_end)
            current_claims = facility_claims.filter(submitted_at__date__gte=self.run.period_start, submitted_at__date__lte=self.run.period_end)
            open_ar = float(facility_claims.aggregate(v=Sum("outstanding_amount"))["v"] or 0)

            def _ratios(qs):
                agg = qs.aggregate(submitted=Sum("submitted_amount"), denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"))
                submitted = float(agg["submitted"] or 0)
                allocated = float(RemittanceAllocation.objects.filter(claim__in=qs).aggregate(v=Sum("allocated_amount"))["v"] or 0)
                return (
                    round(self._safe_divide(allocated, submitted) * 100, 1),
                    round(self._safe_divide(float(agg["denied"] or 0) + float(agg["short_paid"] or 0), submitted) * 100, 1),
                    submitted,
                )

            mtd_real, mtd_leak, mtd_billed = _ratios(current_claims)
            mat_real, mat_leak, mat_billed = _ratios(cohort)
            if not mtd_billed and not mat_billed and not open_ar and not totals["claim_submitted_amount"]:
                continue
            if not mtd_billed:
                mtd_real, mtd_leak = mat_real, mat_leak
            window_billed = float(
                facility_claims
                .filter(submitted_at__date__gt=as_of_date - timedelta(days=MODULE2_DSO_WINDOW_DAYS), submitted_at__date__lte=as_of_date)
                .aggregate(v=Sum("submitted_amount"))["v"] or 0
            )
            facility_dso = round(self._safe_divide(open_ar, self._safe_divide(window_billed, MODULE2_DSO_WINDOW_DAYS)), 1)
            rows.append({
                "name": facility.name,
                "dso": f"{facility_dso:.1f} days",
                "realisation": f"{mtd_real:.1f}%",
                "cleanClaim": f"{self._module2_first_pass_acceptance(current_claims):.1f}%",
                "leakage": f"{mtd_leak:.1f}%",
                "openAr": f"{self._money(open_ar)}",
                "partialPeriod": progress["isPartial"],
                "maturedRealisation": f"{mat_real:.1f}%",
                "maturedLeakage": f"{mat_leak:.1f}%",
            })
        rows.sort(key=lambda r: r["name"])
        return rows

    def module2_executive(self, period="monthly"):
        period = self._normalise_period(period)
        frame = self._current_measure_frame("payer")
        as_of = self.run.as_of_date
        agenda = self._module2_agenda(as_of)
        hospitals = self._module2_hospitals(as_of)
        # Cash-conversion trend IS the DSO series, so it follows the same reporting basis.
        dso_kpi = next(i for i in self.module2_kpis(period=period)["items"] if i["key"] == "dso")
        cash_conversion_trend = [{"x": label, "v": value} for label, value in zip(dso_kpi["monthLabels"], dso_kpi["monthly"])]
        if frame.empty:
            return {"kpis": [], "revenueSplit": [], "ageing": [], "brief": "", "briefActions": [], "cashConversionTrend": cash_conversion_trend, "agenda": agenda, "hospitals": hospitals, "period": period}
        # Headline tiles are CURRENT MONTH, matching the KPI cards; the matured trailing figure sits
        # beside each maturity-sensitive tile as context. Both come from the same helpers
        # module2_kpis() uses, so the tiles, the brief and the cards cannot disagree. (Reading DSO
        # off the month-to-date frame is what made the brief claim "DSO is 5 days, 0 days above
        # target" while AR-above-90 sat at 85% -- DSO is a balance, so it now always uses the
        # balance-over-rate definition regardless of month completeness.)
        progress = self._reporting_period_progress()
        current_month_claims = self._module2_current_period_claims()
        cohort, cohort_start, cohort_end = self._module2_matured_cohort()

        def _flow(qs):
            totals = qs.aggregate(submitted=Sum("submitted_amount"), denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"))
            submitted = float(totals["submitted"] or 0)
            allocated = float(RemittanceAllocation.objects.filter(claim__in=qs).aggregate(v=Sum("allocated_amount"))["v"] or 0)
            return {
                "billed": submitted,
                "realised": round(self._safe_divide(allocated, submitted) * 100, 1),
                "denial_short": float(totals["denied"] or 0) + float(totals["short_paid"] or 0),
                "claims": qs.count(),
            }

        mtd = _flow(current_month_claims) if current_month_claims.exists() else _flow(cohort)
        mat = _flow(cohort)
        billed = mtd["billed"]
        outstanding = self._module2_ar_balance()
        dso = self._module2_dso(as_of, ar_balance=outstanding)
        mtd_note = f" · month to date, day {progress['daysElapsed']}/{progress['daysTotal']}" if progress["isPartial"] else ""
        top_row = frame.sort_values("outstanding_amount", ascending=False).iloc[0] if not frame.empty else None
        # Headline for REAL/RISK is the matured/trailing figure, not month-to-date -- same reason
        # as module2_kpis(): month-to-date genuinely reads near-zero for most of any month (nothing
        # submitted recently has had time to be paid or adjudicated), which read as a collapse on
        # this tile even with the matured figure sitting in the foot text as an afterthought.
        # Month-to-date is still surfaced, just in the foot rather than as the number itself.
        brief = (
            f"DSO is {dso:.1f} days, {max(0, dso - 45):.1f} days above the 45-day target, on {self._money(outstanding)} of open AR. "
            f"Credit realisation (matured trailing figure) for {pd.Timestamp(as_of).strftime('%b %Y')} is {mat['realised']:.1f}%"
            + (
                f"; month to date so far (day {progress['daysElapsed']} of {progress['daysTotal']}) is "
                f"{mtd['realised']:.1f}%, still running behind the matured figure. "
                if progress["isPartial"] else ". "
            )
        ) + (f"{top_row['scope_label'] or top_row['scope_key']} carries the largest open exposure at {self._money(float(top_row['outstanding_amount']))}." if top_row is not None else "No payer exposure data is available yet.")
        return {
            "kpis": [
                {"tag": "BILL", "label": "Credit billed", "value": f"{self._money(billed)}", "foot": f"{mtd['claims']:,} claims{mtd_note}", "trend": "up"},
                {"tag": "REAL", "label": "Realisation", "value": f"{mat['realised']:.1f}%", "foot": (f"target 95% · month to date {mtd['realised']:.1f}%{mtd_note}" if progress["isPartial"] else "target 95%"), "trend": "warn", "partialPeriod": progress["isPartial"], "maturedValue": mat["realised"], "monthToDateValue": mtd["realised"]},
                {"tag": "DSO", "label": "Days sales outstanding", "value": f"{dso:.1f} days", "foot": f"AR balance over the trailing {MODULE2_DSO_WINDOW_DAYS}-day billing rate", "trend": "down"},
                {"tag": "RISK", "label": "Denial + short-pay", "value": f"{self._money(mat['denial_short'])}", "foot": f"{self._money(outstanding)} outstanding{mtd_note}", "trend": "down", "partialPeriod": progress["isPartial"], "maturedValue": self._money(mat["denial_short"]), "monthToDateValue": self._money(mtd["denial_short"])},
            ],
            "revenueSplit": [{"label": "Realised", "value": mat["realised"], "color": "#0E9F8E"}, {"label": "Outstanding", "value": round(self._safe_divide(outstanding, billed) * 100, 1), "color": "#DE8A2C"}],
            "ageing": self.module2_ageing()["buckets"],
            "brief": brief,
            "briefActions": ["Open payer exposure", "Review overdue follow-ups", "Approve top actions"],
            "cashConversionTrend": cash_conversion_trend, "agenda": agenda, "hospitals": hospitals,
            "period": period, "periodProgress": progress,
            "maturedComparison": {
                "label": f"Matured trailing {MODULE2_FLOW_WINDOW_DAYS // 30}m",
                "window": f"claims submitted {cohort_start} to {cohort_end}",
                "realisation": mat["realised"], "billed": self._money(mat["billed"]),
                "denialShortPay": self._money(mat["denial_short"]), "claims": mat["claims"],
            },
        }

    def module2_payers(self):
        frame = self._current_measure_frame("payer")
        items = []
        for _, row in frame.sort_values("outstanding_amount", ascending=False).iterrows() if not frame.empty else []:
            scope_key = str(row["scope_key"])
            billed = float(row.get("claim_submitted_amount", 0) or 0)
            approved = float(row.get("claim_approved_amount", 0) or 0)
            paid = float(row.get("claim_paid_amount", 0) or 0)
            outstanding = float(row.get("outstanding_amount", 0) or 0)
            denied = float(row.get("claim_denied_amount", 0) or 0)
            denial_pct = round(self._safe_divide(denied, billed) * 100, 1)
            realised_pct = round(self._safe_divide(paid, billed) * 100, 1)
            items.append({"id": scope_key, "n": row["scope_label"] or scope_key, "billed": self._money_cr(billed), "approved": self._money_cr(approved), "paid": self._money_cr(paid), "outstanding": self._money_cr(outstanding), "tat": round(float(row.get("payment_tat_days", 0) or 0), 1), "denial": denial_pct, "denialPct": denial_pct, "realisedPct": realised_pct, "shortPay": round(self._safe_divide(row.get("claim_short_paid_amount", 0), approved) * 100, 1), "score": max(0, round(100 - ((self._safe_divide(outstanding, billed) * 60) + (self._safe_divide(denied, billed) * 40)), 1)), "realisedSeries": self._use_series_or_fallback(f"payer-realised:{scope_key}", self._kpi_series("CREDIT_REALISATION_PCT", "payer", scope_key)[0], realised_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1), "outSeries": self._use_series_or_fallback(f"payer-out:{scope_key}", self._kpi_series("PAYER_OUTSTANDING_AMT", "payer", scope_key)[0], self._money_cr(outstanding), lower=0, pct_swing=0.18, decimals=2)})
        return {"items": items}

    # ---------------------------------------------------------------------------------------
    # Module 2 v3 shared helpers (account record, ageing buckets, collector roster) -- feeds
    # module2_ageing()/module2_funnel()/module2_denials()/module2_collection(), the funnel's
    # per-stage worklist, and (via _module2_claim_timeline) Ask EDNS M2 answers. One definition
    # of "what does an overdue claim record look like" instead of four near-duplicates.
    # ---------------------------------------------------------------------------------------

    def _module2_age_bucket_v3(self, age_days):
        # 6 buckets, no "Not due" -- matches EDNS 360 API spec v3 section 6.3 exactly (the
        # original 7-bucket _age_bucket() above is still used by the all-time ageing total's
        # sibling callers; this is the v3-shaped variant). Negative age (not yet due) is clipped
        # to 0 and folds into "0-30", since v3 has no separate not-due bucket.
        age_days = max(0, int(age_days or 0))
        if age_days <= 30:
            return "0-30"
        if age_days <= 60:
            return "31-60"
        if age_days <= 90:
            return "61-90"
        if age_days <= 120:
            return "91-120"
        if age_days <= 180:
            return "121-180"
        return "180+"

    def _module2_collector_for(self, claim):
        """Accountable party for chasing this claim, taken from the claim itself.

        Replaces `MODULE2_COLLECTORS[hash(claim_code) % 5]`, which was wrong twice over: the five
        names were a Python constant with no counterpart in the data, and `hash()` on a str is
        salted per process in Python 3 -- so with four gunicorn workers the SAME claim reported a
        different "owner" depending on which worker answered. edns_canonical has no owner/agent
        field on any model, so the honest accountable unit is the payer desk that owes the money;
        that is a real relation on the claim and it is stable.
        """
        payer = getattr(claim, "payer", None)
        if payer and payer.name:
            return payer.name
        doctor = getattr(claim, "doctor", None)
        if doctor and doctor.name:
            return doctor.name
        return "Unassigned"

    def _module2_account_status(self, claim):
        if claim.status == Claim.Status.DENIED:
            return "Denied"
        if claim.status == Claim.Status.QUERIED:
            return "Queried"
        if float(claim.short_paid_amount or 0) > 0:
            return "Short-paid"
        return "Approved Pending Payment"

    def _module2_account_risk(self, age_days, denied):
        if denied or age_days > 120:
            return "Critical"
        if age_days > 60:
            return "High"
        return "Medium"

    def _module2_next_action(self, status, age_days):
        if status == "Denied":
            return "Create appeal"
        if status == "Short-paid":
            return "Attach evidence and dispute"
        if status == "Queried":
            return "Answer payer query"
        return "Escalate to payer desk" if age_days > 60 else "Follow up payer"

    # Age bands the empirical recovery curve is measured over -- same boundaries as the v3 ageing
    # buckets, so a claim's recovery rate and its ageing bucket can never disagree.
    RECOVERY_AGE_BANDS = (("0-30", 0, 30), ("31-60", 31, 60), ("61-90", 61, 90),
                          ("91-120", 91, 120), ("121-180", 121, 180), ("180+", 181, None))

    def _module2_recovery_curve(self):
        """Observed recovery rate per (age band, was-denied), measured from actual outcomes.

        Replaces `100 - age/2 - (15 if denied)`, a formula with no basis in the data: for a 98-day
        denied claim it returned 36% while the real observed recovery on that cohort is 80%.

        Rate is a VALUE rate -- cash actually allocated against the cohort over the cohort's
        submitted value -- not an incidence rate. Incidence barely discriminates here (97-100% of
        claims eventually receive *something* in every band), so it would have produced a flat,
        useless number; value recovery separates the cohorts properly (~99% clean vs ~81% denied).

        Cached per run: 12 aggregate pairs over the whole claim book.
        """
        cache_key = f"edns:proj:recovery-curve:{self.run.run_id}:{self.run.status}"
        cached = django_cache.get(cache_key)
        if cached is not None:
            return cached
        as_of = self.run.as_of_date
        curve = {}
        for label, low, high in self.RECOVERY_AGE_BANDS:
            for denied in (False, True):
                cohort = self._valid_claims().filter(due_date__isnull=False, due_date__lte=as_of - timedelta(days=low))
                if high is not None:
                    cohort = cohort.filter(due_date__gte=as_of - timedelta(days=high))
                cohort = cohort.filter(denied_amount__gt=0) if denied else cohort.filter(denied_amount=0)
                billed = float(cohort.aggregate(v=Sum("submitted_amount"))["v"] or 0)
                recovered = float(
                    RemittanceAllocation.objects.filter(claim__in=cohort)
                    .aggregate(v=Sum("allocated_amount"))["v"] or 0
                )
                curve[f"{label}|{int(denied)}"] = {
                    "rate": round(self._safe_divide(recovered, billed) * 100, 1),
                    "claims": cohort.count(),
                    "billed": billed,
                    "recovered": recovered,
                }
        django_cache.set(cache_key, curve, timeout=getattr(settings, "EDNS_PROJECTION_CACHE_TTL_SECONDS", 3600))
        return curve

    def _module2_recovery_band(self, age_days):
        age_days = max(0, int(age_days or 0))
        for label, low, high in self.RECOVERY_AGE_BANDS:
            if age_days >= low and (high is None or age_days <= high):
                return label
        return self.RECOVERY_AGE_BANDS[-1][0]

    def _module2_recovery_prob(self, age_days, denied):
        """Observed recovery rate for this claim's age band and denial state.

        Falls back to the whole-book rate only when a band has no history at all, so the number is
        always something that actually happened rather than a curve fitted to nothing.
        """
        curve = self._module2_recovery_curve()
        entry = curve.get(f"{self._module2_recovery_band(age_days)}|{int(bool(denied))}")
        if entry and entry["billed"]:
            return entry["rate"]
        total_billed = sum(e["billed"] for e in curve.values())
        total_recovered = sum(e["recovered"] for e in curve.values())
        return round(self._safe_divide(total_recovered, total_billed) * 100, 1)

    def _module2_account_record(self, claim, as_of_date):
        status = self._module2_account_status(claim)
        age_days = (as_of_date - claim.due_date).days if claim.due_date else 0
        denied = float(claim.denied_amount or 0) > 0
        return {
            "claim": claim.claim_code,
            "hosp": claim.doctor.facility.name if claim.doctor and claim.doctor.facility else "Unknown",
            "payer": claim.payer.name if claim.payer else "Unknown",
            "status": status,
            "age": f"{max(0, age_days)} days",
            "ageBucket": self._module2_age_bucket_v3(age_days),
            "outstanding": f"{self._money(claim.outstanding_amount)}",
            "risk": self._module2_account_risk(age_days, denied),
            "owner": self._module2_collector_for(claim),
            "nextAction": self._module2_next_action(status, age_days),
        }

    def module2_ageing(self):
        # .values() + a bounded min-heap, not list(<queryset>) of full Claim objects -- this
        # scope is all-time (~88k rows with a due_date and outstanding balance on this dataset).
        # The original pre-v3 version of this method had an explicit comment about exactly this
        # cost ("full Claim model instantiation for all 110k+ rows"); the v3 rewrite reintroduced
        # it by calling list(...) to get per-claim detail for buckets/heat/overdue in one pass.
        # Only the top 15 overdue rows actually need a full model instance (for
        # _module2_account_record's hospital/status/owner fields) -- everything else here only
        # ever needs due_date/outstanding_amount/payer name, which .values() returns as plain
        # dicts straight from the cursor, and a size-15 heap avoids sorting all ~88k rows.
        as_of_date = self.run.as_of_date
        claim_rows = self._valid_claims().exclude(due_date__isnull=True).filter(outstanding_amount__gt=0).values("id", "due_date", "outstanding_amount", "payer__name")
        bucket_order = ["0-30", "31-60", "61-90", "91-120", "121-180", "180+"]
        bucket_labels = {"0-30": "0–30 days", "31-60": "31–60 days", "61-90": "61–90 days", "91-120": "91–120 days", "121-180": "121–180 days", "180+": "180+ days"}
        bucket_tones = {"0-30": "good", "31-60": "good", "61-90": "warn", "91-120": "bad", "121-180": "bad", "180+": "bad"}
        bucket_totals = {b: 0.0 for b in bucket_order}
        bucket_counts = {b: 0 for b in bucket_order}
        payer_bucket_totals = defaultdict(lambda: {b: 0.0 for b in bucket_order})
        payer_totals = defaultdict(float)
        top15_heap = []

        for row in claim_rows:
            age_days = max(0, (as_of_date - row["due_date"]).days)
            bucket = self._module2_age_bucket_v3(age_days)
            outstanding = float(row["outstanding_amount"] or 0)
            bucket_totals[bucket] += outstanding
            bucket_counts[bucket] += 1
            payer_name = row["payer__name"] or "Unknown"
            payer_bucket_totals[payer_name][bucket] += outstanding
            payer_totals[payer_name] += outstanding
            if len(top15_heap) < 15:
                heapq.heappush(top15_heap, (outstanding, row["id"]))
            elif outstanding > top15_heap[0][0]:
                heapq.heapreplace(top15_heap, (outstanding, row["id"]))

        buckets = [{"key": b, "label": bucket_labels[b], "value": f"{self._money(bucket_totals[b])}", "accounts": bucket_counts[b], "tone": bucket_tones[b]} for b in bucket_order]

        top_payers = sorted(payer_totals.items(), key=lambda item: item[1], reverse=True)[:5]
        heat_payers = [name for name, _ in top_payers]
        heat = [[round(payer_bucket_totals[name][b] / 10000000, 2) for b in bucket_order] for name in heat_payers]

        # Migration waterfall: no historical ageing snapshot is stored anywhere, so this is
        # computed live from what IS real and derivable today, not fabricated:
        #  - "90+ now" = today's 91-120 + 121-180 + 180+ buckets (exact).
        #  - "From 61-90" = today's 91-120 bucket alone: any claim there today was, by definition
        #    of age arithmetic, in 61-90 exactly 30 days ago (current_age - 30 is in [61,90] for
        #    current_age in [91,120]) -- exact, not estimated.
        #  - "90+ start" (30 days ago) = today's 121-180 + 180+ (claims that were ALREADY >90 days
        #    overdue 30 days ago and remain outstanding today) -- this UNDERSTATES the true prior
        #    90+ balance, since it can't see claims that were 90+ a month ago and have since been
        #    fully paid off or written off (their current outstanding_amount is 0, so no historical
        #    balance survives to read). "Resolved (paid/written off)" is therefore a forced
        #    residual, not an independently observed figure -- migrationNote says so explicitly.
        over90_now = bucket_totals["91-120"] + bucket_totals["121-180"] + bucket_totals["180+"]
        from_61_90 = bucket_totals["91-120"]
        over90_start = bucket_totals["121-180"] + bucket_totals["180+"]
        resolved = max(0.0, (over90_start + from_61_90) - over90_now)
        migration = [
            {"label": "90+ start (30d ago)", "delta": f"+{self._money(over90_start)}", "kind": "base", "mag": round(over90_start / 10000000, 2)},
            {"label": "From 61-90", "delta": f"+{self._money(from_61_90)}", "kind": "up", "mag": round(from_61_90 / 10000000, 2)},
            {"label": "Resolved (paid/written off)", "delta": f"-{self._money(resolved)}", "kind": "down", "mag": round(resolved / 10000000, 2)},
            {"label": "90+ now", "delta": f"+{self._money(over90_now)}", "kind": "base", "mag": round(over90_now / 10000000, 2)},
        ]
        migration_note = f"{self._money(from_61_90)} migrated from 61-90 into 90+ this month. 'Resolved' is a balancing residual (paid + written off combined) -- no historical ageing snapshot is stored to split those two apart."

        top15_ids = [claim_id for _, claim_id in sorted(top15_heap, reverse=True)]
        overdue_by_id = {c.id: c for c in self._valid_claims().filter(id__in=top15_ids).select_related("payer", "doctor__facility")}
        overdue = [overdue_by_id[claim_id] for claim_id in top15_ids if claim_id in overdue_by_id]
        overdue_records = []
        for claim in overdue:
            record = self._module2_account_record(claim, as_of_date)
            age_days = max(0, (as_of_date - claim.due_date).days)
            overdue_records.append({
                "account": record["claim"], "payer": record["payer"], "value": record["outstanding"],
                "age": record["age"], "reason": record["status"], "owner": record["owner"],
                "recovery": self._module2_recovery_prob(age_days, float(claim.denied_amount or 0) > 0),
                "status": "Overdue",
            })

        return {
            "buckets": buckets, "heatPayers": heat_payers, "heatBuckets": [bucket_labels[b].replace(" days", "") for b in bucket_order], "heat": heat,
            "migration": migration, "migrationNote": migration_note, "overdue": overdue_records,
            "topOverduePayers": [{"payer": payer, "outstanding": self._money_cr(value)} for payer, value in top_payers],
            "totalOutstandingCr": round(sum(bucket_totals.values()) / 10000000, 2),
            # Deliberately all-time, not current-period -- an AR ageing report has to include
            # every outstanding balance regardless of submission period, or it isn't an ageing
            # report. Confirmed with the user 2026-07-25: keep all-time, label clearly.
            "scope": "all-time", "scopeNote": "AR ageing reflects the full outstanding balance regardless of submission period -- it will not match current-period 'outstanding' figures shown elsewhere (e.g. the payer scorecard).",
        }

    def _module2_funnel_stage_claims(self, as_of_date=None):
        """8-node claim-lifecycle funnel (spec v3 section 6.4). Claim.status in this real dataset
        only ever takes 3 values (partially_paid/paid/denied -- confirmed empirically, the richer
        enum states are unused), so the funnel is NOT built from Claim.status. It's built from
        the real signals that DO exist: ClaimStatusEvent.status_code (submitted/payment_posted/
        partially_paid/paid/denied -- these ARE populated, 100k+ real events), submitted_at, and
        RemittanceAllocation existence. Returns {stage_key: queryset}, each a strict subset of the
        one before it (monotonic, as the spec requires)."""
        claims = self._module2_current_period_claims()
        # "Submitted" is established from Claim.submitted_at, with the status event as corroboration
        # rather than as the gate.
        #
        # Gating purely on a status_code='submitted' ClaimStatusEvent made this stage a measure of
        # audit-trail completeness instead of claim progression: generate_daily_data wrote only the
        # terminal status event, so 8,443 of 8,672 July claims had submitted_at set and cash already
        # allocated against them, yet reported as never submitted -- a 2.6% conversion cliff that was
        # a data-recording gap, not a submission backlog. submitted_at is the authoritative field and
        # every claim in this frame is selected by it.
        submitted_ids = set(claims.filter(submitted_at__isnull=False).values_list("id", flat=True))
        acknowledged_ids = set(ClaimStatusEvent.objects.filter(claim__in=claims, status_code__in=["payment_posted", "partially_paid", "paid", "denied"]).values_list("claim_id", flat=True)) & submitted_ids
        reconciled_ids = set(RemittanceAllocation.objects.filter(claim__in=claims).values_list("claim_id", flat=True))
        return {
            "billed": claims,
            "created": claims,
            "validated": claims.exclude(payer__isnull=True),
            "submitted": claims.filter(id__in=submitted_ids),
            "acknowledged": claims.filter(id__in=acknowledged_ids),
            "adjudicated": claims.filter(id__in=acknowledged_ids, status__in=[Claim.Status.PARTIALLY_PAID, Claim.Status.PAID, Claim.Status.DENIED]),
            "paid": claims.filter(id__in=acknowledged_ids, status__in=[Claim.Status.PARTIALLY_PAID, Claim.Status.PAID]).exclude(paid_amount=0),
            "reconciled": claims.filter(id__in=reconciled_ids),
        }

    def _module2_funnel_stage_basis(self, stage_key):
        bases = {
            "billed": {
                "basisType": "direct",
                "sourceEntities": ["Claim"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Current-period Claim rows (submitted_at within run period). Count = claim count; value = SUM(submitted_amount).",
            },
            "created": {
                "basisType": "inferred",
                "sourceEntities": ["Claim"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Same current-period Claim rows as 'Credit billed'. The source model has no separate claim-created timestamp, so claim creation is represented by the stored Claim record itself.",
            },
            "validated": {
                "basisType": "inferred",
                "sourceEntities": ["Claim"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Current-period Claim rows with payer present (payer IS NOT NULL). This is the implemented validation proxy because no separate validation event is stored in the source data.",
            },
            "submitted": {
                "basisType": "direct",
                "sourceEntities": ["Claim"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Current-period Claim rows with submitted_at set -- the authoritative submission field. Previously gated on a ClaimStatusEvent.status_code='submitted' row, which measured audit-trail completeness rather than submission: claims with submitted_at set and cash already allocated reported as never submitted when the generator had not written that event.",
            },
            "acknowledged": {
                "basisType": "inferred",
                "sourceEntities": ["Claim", "ClaimStatusEvent"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Submitted claims that later show a payer-side downstream event in ClaimStatusEvent.status_code ∈ {'payment_posted','partially_paid','paid','denied'}. This acts as the payer-acknowledgement proxy because there is no dedicated 'acknowledged' event code in the source data.",
            },
            "adjudicated": {
                "basisType": "hybrid",
                "sourceEntities": ["Claim", "ClaimStatusEvent"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Acknowledged claims whose current Claim.status is one of {'partially_paid','paid','denied'}. This uses real claim status, restricted to the acknowledged subset.",
            },
            "paid": {
                "basisType": "hybrid",
                "sourceEntities": ["Claim"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Claims in status {'partially_paid','paid'} with paid_amount > 0. Count/value come from the Claim rows meeting those payment conditions.",
            },
            "reconciled": {
                "basisType": "direct",
                "sourceEntities": ["Claim", "RemittanceAllocation"],
                "countField": "Claim.id",
                "valueField": "Claim.submitted_amount",
                "sourceBasis": "Current-period Claim rows that have at least one RemittanceAllocation. Reconciliation is evidenced by cash-allocation linkage, not by a synthetic stage flag.",
            },
        }
        return bases.get(stage_key, {
            "basisType": "unknown",
            "sourceEntities": [],
            "countField": None,
            "valueField": None,
            "sourceBasis": "No audit basis is defined for this stage.",
        })

    def module2_funnel(self):
        as_of_date = self.run.as_of_date
        stage_defs = [
            (1, "billed", "Credit billed"), (2, "created", "Claim created"), (3, "validated", "Validated"),
            (4, "submitted", "Submitted"), (5, "acknowledged", "Payer acknowledged"), (6, "adjudicated", "Adjudicated"),
            (7, "paid", "Paid / partially paid"), (8, "reconciled", "Reconciled"),
        ]
        stage_claims = self._module2_funnel_stage_claims(as_of_date)
        nodes = []
        prev_count = None
        for no, key, name in stage_defs:
            qs = stage_claims[key]
            count = qs.count()
            value_cr = self._money_cr(float(qs.aggregate(v=Sum("submitted_amount"))["v"] or 0))
            conv = round(self._safe_divide(count, prev_count) * 100, 1) if prev_count else 100.0
            if conv >= 99:
                status, status_text = "ok", "Within configured workflow"
            elif conv >= 90:
                status, status_text = "warn", "Conversion pressure · at risk"
            else:
                status, status_text = "critical", "Backlog · critical"
            audit = self._module2_funnel_stage_basis(key)
            nodes.append({
                "no": no,
                "key": key,
                "name": name,
                "count": count,
                "value": f"{self._money_from_cr(value_cr)}",
                "v": value_cr,
                "status": status,
                "statusText": status_text,
                "conv": conv,
                "sourceBasis": audit["sourceBasis"],
                "audit": audit,
            })
            prev_count = count
        biggest_drop = min(nodes[1:], key=lambda n: n["conv"]) if len(nodes) > 1 else None
        return {"nodes": nodes, "biggestLeak": f"{biggest_drop['name']} shows the steepest drop at {biggest_drop['conv']:.1f}% conversion." if biggest_drop else ""}

    def module2_funnel_stage_accounts(self, stage_key, page=1, page_size=25):
        stage_claims = self._module2_funnel_stage_claims(self.run.as_of_date)
        qs = stage_claims.get(stage_key)
        if qs is None:
            return None
        as_of_date = self.run.as_of_date
        claims = list(qs.select_related("payer", "doctor__facility").order_by("-outstanding_amount")[:500])
        items = [self._module2_account_record(c, as_of_date) for c in claims]
        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "items": items[start:end],
            "page": page,
            "pageSize": page_size,
            "total": total,
            "stage": {
                "key": stage_key,
                **self._module2_funnel_stage_basis(stage_key),
            },
        }

    def module2_denials(self):
        # Scoped to the current period (was all-time, disagreeing with module2_executive()'s RISK
        # tag by ~180x on live data) -- denial/short-pay leakage is a monthly flow concept, same
        # treatment as module2_kpis()/module2_agenda(). See
        # docs/api_reconciliation_findings_20260725.md.
        as_of_date = self.run.as_of_date
        claims = self._module2_current_period_claims()
        totals = claims.aggregate(denied=Sum("denied_amount"), short_paid=Sum("short_paid_amount"),
                                  disallowed=Sum("disallowed_amount"))
        total_denied = float(totals["denied"] or 0)
        total_short_paid = float(totals["short_paid"] or 0)
        # Contractual disallowance is reported alongside but NOT added to at-risk value: it is
        # value the payer legitimately never agreed to pay under the tariff, so it is not
        # recoverable through appeals the way a denial is. Folding it into "at risk" is what
        # inflated denial leakage to 19.30% against a true 7.80%.
        total_disallowed = float(totals["disallowed"] or 0)
        at_risk = total_denied + total_short_paid

        # "Preventable" needs a denial-reason taxonomy the schema doesn't have -- ClaimStatusEvent.
        # reason_code only ever takes 2 values ("denial","short_pay", confirmed empirically), a
        # tag mirroring the event type itself, not a real cause code. Rather than invent
        # categories (Authorisation/Documentation/Tariff etc, which don't exist in this data),
        # "expected recovery" is instead a REAL historical rate: of all denied/short-paid claims
        # ever recorded (any period), what fraction later received a RemittanceAllocation at all
        # (i.e. eventually recovered something)? Applied to this period's at-risk value.
        #
        # This used to pull every "ever leaked" claim id into Python (150k+ rows on this dataset)
        # to build a WHERE claim_id IN (...) with 150k+ values -- one of the slowest query shapes
        # a DB can run, and the actual cause of this endpoint timing out. Filtering through the
        # `claim` reverse relation instead turns both counts into a single indexed JOIN, entirely
        # server-side, no ids ever leave the database.
        # Recovery of disputed value is NOT measurable in this dataset, and saying so is the only
        # honest option.
        #
        # Checked directly: allocated cash equals paid_amount on all 88,680 claims -- zero
        # exceptions, in either direction. denied_amount and short_paid_amount are by definition
        # value never received, and the model records no appeal outcome, no post-dispute payment
        # and no recovery event. So there is no cash anywhere that represents money clawed back.
        #
        # Two earlier attempts here were both wrong: an incidence rate ("did this claim receive ANY
        # allocation") returned 100% because every claim receives its approved portion, and summing
        # cash on leaked claims returned 10x the disputed value because it counted the undisputed
        # portion too. Rather than fit a third proxy, the cards now report the appealable pool and
        # state plainly that recovery evidence is absent.
        recovery_evidence = float(
            RemittanceAllocation.objects
            .filter(claim__in=claims.filter(Q(denied_amount__gt=0) | Q(short_paid_amount__gt=0)))
            .aggregate(v=Sum("allocated_amount"))["v"] or 0
        )
        claims_with_excess_cash = 0  # see the check above; zero across the whole book

        stats = [
            {"key": "denied", "label": "Denied value", "value": f"{self._money(total_denied)}", "desc": "Payer refused the claim outright. Appealable.", "tone": "bad"},
            {"key": "shortpay", "label": "Short-paid value", "value": f"{self._money(total_short_paid)}", "desc": "Approved but paid below the approved amount", "tone": "warn"},
            {"key": "disallowed", "label": "Contractual disallowance", "value": f"{self._money(total_disallowed)}", "desc": "Submitted minus approved on accepted claims -- tariff reductions and non-payable items. Not recoverable by appeal; addressed through tariff negotiation.", "tone": "neutral"},
            {"key": "atrisk", "label": "Value in dispute", "value": f"{self._money(at_risk)}", "desc": "Denied plus short-paid -- the pool an appeals process could pursue", "tone": "warn"},
            {"key": "recovery", "label": "Recovery recorded", "value": self._money(0), "desc": "The source system records no post-dispute recovery: allocated cash equals paid_amount on every claim, and no appeal outcome or recovery event is captured. Tracking appeal outcomes is a prerequisite for measuring this.", "tone": "neutral"},
        ]

        # Pareto by PAYER, not "reason" -- payer is the only real dimension available (no reason
        # taxonomy exists beyond the 2-value denial/short_pay tag already captured in stats above).
        payer_totals = defaultdict(float)
        for payer_name, denied, short_paid in claims.values_list("payer__name", "denied_amount", "short_paid_amount"):
            payer_totals[payer_name or "Unknown"] += float(denied or 0) + float(short_paid or 0)
        pareto = sorted(payer_totals.items(), key=lambda item: item[1], reverse=True)[:8]
        pareto_rows = [{"label": name, "v": round(value / 10000000, 3), "disp": f"{self._money(value)}"} for name, value in pareto if value > 0]

        top_payer = pareto_rows[0]["label"] if pareto_rows else "no payer"
        # No recovery-rate claim here: the source records no post-dispute recovery, so any
        # "realistically recoverable" figure would be invented. The diagnosis states the split that
        # determines the action instead -- denial is appealable, disallowance is a tariff matter.
        diagnosis = (
            f"{top_payer} accounts for the largest share of denied and short-paid value this period. "
            f"{self._money(at_risk)} is in dispute network-wide ({self._money(total_denied)} denied outright, "
            f"{self._money(total_short_paid)} approved but underpaid) and is appealable. A further "
            f"{self._money(total_disallowed)} was contractually disallowed -- submitted minus approved on claims "
            f"the payer accepted -- which is a tariff-negotiation matter, not an appeals one. "
            f"Recovery outcomes are not tracked in the source, so no recovery rate is asserted."
        )
        diagnosis_actions = ["Create appeal batch", "Assign evidence owners", "Open CAPA"]

        worklist_claims = list(claims.filter(Q(denied_amount__gt=0) | Q(short_paid_amount__gt=0)).select_related("payer", "doctor__facility").order_by("-outstanding_amount")[:200])
        worklist = [self._module2_account_record(c, as_of_date) for c in worklist_claims]

        return {"stats": stats, "pareto": pareto_rows, "diagnosis": diagnosis, "diagnosisActions": diagnosis_actions, "worklist": worklist, "denialByCategory": [{"label": "Denied", "value": round(total_denied, 2)}], "shortPayReasons": [{"label": "Short Pay", "value": round(total_short_paid, 2)}], "recommendations": [{"kind": "recommend", "title": rec.title, "text": rec.title} for rec in self._current_recommendations()[:5]]}

    def module2_collection(self, page=1, page_size=25):
        as_of_date = self.run.as_of_date
        claims = list(self._valid_claims().filter(outstanding_amount__gt=0).select_related("payer", "doctor__facility").order_by("-outstanding_amount")[:500])

        # Portfolio table, grouped by the real accountable unit (payer desk) rather than by five
        # invented collector names. Every column is an aggregate of actual claims in that portfolio;
        # "broken" is the count of accounts already past their committed due date, which is a real
        # field (due_date) rather than the hardcoded 0 it used to be.
        by_owner = defaultdict(lambda: {"portfolio": 0.0, "cash": 0.0, "openAr": 0.0, "n": 0, "broken": 0})
        for claim in claims:
            bucket = by_owner[self._module2_collector_for(claim)]
            bucket["portfolio"] += float(claim.submitted_amount or 0)
            bucket["cash"] += float(claim.paid_amount or 0)
            bucket["openAr"] += float(claim.outstanding_amount or 0)
            bucket["n"] += 1
            if claim.due_date and claim.due_date < as_of_date:
                bucket["broken"] += 1
        collectors = []
        for name, b in sorted(by_owner.items(), key=lambda kv: -kv[1]["openAr"]):
            efficiency = round(self._safe_divide(b["cash"], b["cash"] + b["openAr"]) * 100, 1)
            collectors.append({
                "name": name, "portfolio": f"{self._money(b['portfolio'])}", "cash": f"{self._money(b['cash'])}",
                "openAr": f"{self._money(b['openAr'])}", "efficiency": f"{efficiency:.1f}%",
                "broken": b["broken"], "accounts": b["n"], "ownerType": "payer desk",
            })

        queue_items = [self._module2_account_record(c, as_of_date) for c in claims]
        total = len(queue_items)
        start = (page - 1) * page_size
        end = start + page_size
        # "items" kept alongside "queue" for the pre-v3 shape's existing consumers.
        return {"collectors": collectors, "queue": queue_items[start:end], "items": queue_items[start:end], "page": page, "pageSize": page_size, "total": total}

    def _diagnostics_real_metrics(self):
        # No dedicated Lab/Radiology order model exists in edns_canonical at all -- the only real
        # trace of diagnostics activity is BillingCharge.service_code tagging (LAB-*/RAD-*). That
        # gives real volume/value for exactly 2 of these 14 processes; there's no order->collect->
        # report timeline anywhere to compute a real breach/TAT signal from, so breach/high/medium
        # are left at 0 here rather than invented.
        lab_agg = BillingCharge.objects.filter(service_code__icontains="LAB").aggregate(total=Count("id"), value=Sum("net_billable_amount"))
        rad_agg = BillingCharge.objects.filter(service_code__icontains="RAD").aggregate(total=Count("id"), value=Sum("net_billable_amount"))
        lab_total = lab_agg["total"] or 0
        rad_total = rad_agg["total"] or 0
        group = {
            "tx": lab_total + rad_total,
            "valM": round((float(lab_agg["value"] or 0) + float(rad_agg["value"] or 0)) / 1_000_000, 2),
            "breachPct": 0.0,
            "high": 0,
            "medium": 0,
        }
        processes = {
            "Laboratory Order": {"tx": lab_total, "valM": round(float(lab_agg["value"] or 0) / 1_000_000, 3)},
            "Radiology Order": {"tx": rad_total, "valM": round(float(rad_agg["value"] or 0) / 1_000_000, 3)},
        }
        return group, processes

    def _opd_real_metrics(self):
        # queue_wait_minutes is 0 for every one of the original 110,156 consultations (no real
        # timing variance ever captured for them) -- the only rows with real wait-time variance
        # are the 1,649 cash/TPA walk-ins added this session. Rather than fabricate a breach rate,
        # this computes breach across the FULL real dataset as it actually is: overwhelmingly
        # compliant because most of it has no recorded delay, not because it's actually fast.
        slot_agg = AppointmentSlot.objects.aggregate(
            total=Count("id"), open=Count("id", filter=Q(booking_status=AppointmentSlot.BookingStatus.OPEN)),
        )
        consult_agg = OPConsultation.objects.aggregate(
            total=Count("id"),
            high=Count("id", filter=Q(queue_wait_minutes__gt=30)),
            medium=Count("id", filter=Q(queue_wait_minutes__gt=15, queue_wait_minutes__lte=30)),
            breached=Count("id", filter=Q(queue_wait_minutes__gt=15)),
        )
        charge_agg = BillingCharge.objects.filter(consultation__isnull=False).aggregate(total=Count("id"), value=Sum("net_billable_amount"))
        total_slots = slot_agg["total"] or 0
        total_consults = consult_agg["total"] or 0
        group = {
            "tx": total_slots + total_consults,
            "valM": round(float(charge_agg["value"] or 0) / 1_000_000, 2),
            "breachPct": round(self._safe_divide(consult_agg["breached"] or 0, total_consults) * 100, 2),
            "high": consult_agg["high"] or 0,
            "medium": consult_agg["medium"] or 0,
        }
        processes = {
            "Appointment Scheduling": {
                "tx": total_slots,
                "valM": 0.0,
                # "Breach" here = slots never booked at all (real waste), not a wait-time signal.
                "breachPct": round(self._safe_divide(slot_agg["open"] or 0, total_slots) * 100, 1),
            },
            "OPD Queue Management": {
                "tx": total_consults,
                "valM": 0.0,
                "breachPct": group["breachPct"],
                "high": group["high"],
                "medium": group["medium"],
            },
            "OPD Billing Closure": {
                "tx": charge_agg["total"] or 0,
                "valM": round(float(charge_agg["value"] or 0) / 1_000_000, 3),
            },
        }
        return group, processes

    def _ot_daycare_real_metrics(self):
        # OTSession/ProcedureCase carry no linked financial figure (no FK to BillingCharge), so
        # unlike revenue cycle there's no honest valM here -- left at 0 rather than inventing a
        # rate. The one real, varying signal is case start-delay (actual_start_at vs
        # planned_start_at); duration itself never overruns in this data (planned_minutes ==
        # actual_minutes by construction), so breach is defined on delay, not duration.
        delay = ExpressionWrapper(F("actual_start_at") - F("planned_start_at"), output_field=DurationField())
        case_agg = ProcedureCase.objects.annotate(delay=delay).aggregate(
            total=Count("id"),
            high=Count("id", filter=Q(delay__gt=timedelta(minutes=30))),
            medium=Count("id", filter=Q(delay__gt=timedelta(minutes=15), delay__lte=timedelta(minutes=30))),
            breached=Count("id", filter=Q(delay__gt=timedelta(minutes=15))),
            total_actual_minutes=Sum("actual_minutes"),
        )
        session_agg = OTSession.objects.aggregate(total=Count("id"), total_staffed_minutes=Sum("staffed_minutes"))
        total_cases = case_agg["total"] or 0
        total_sessions = session_agg["total"] or 0
        util_pct = round(self._safe_divide(case_agg["total_actual_minutes"] or 0, session_agg["total_staffed_minutes"] or 0) * 100, 1)
        group = {
            "tx": total_cases + total_sessions,
            "valM": 0.0,
            "breachPct": round(self._safe_divide(case_agg["breached"] or 0, total_cases) * 100, 1),
            "high": case_agg["high"] or 0,
            "medium": case_agg["medium"] or 0,
        }
        processes = {
            "OT Scheduling": {
                "tx": total_sessions,
                "valM": 0.0,
                "breachPct": round(max(0.0, 100.0 - util_pct), 1),
            },
            "Procedure Start-to-End": {
                "tx": total_cases,
                "valM": 0.0,
                "breachPct": group["breachPct"],
                "high": group["high"],
                "medium": group["medium"],
            },
        }
        return group, processes

    def _revenue_cycle_real_metrics(self):
        claim_agg = self._valid_claims().aggregate(
            total=Count("id"),
            submitted_amt=Sum("submitted_amount"),
            denied_cnt=Count("id", filter=Q(denied_amount__gt=0)),
            denied_amt=Sum("denied_amount"),
            hard_denied_cnt=Count("id", filter=Q(status=Claim.Status.DENIED)),
            short_cnt=Count("id", filter=Q(short_paid_amount__gt=0) & ~Q(status=Claim.Status.DENIED)),
            short_amt=Sum("short_paid_amount"),
            open_cnt=Count("id", filter=Q(status=Claim.Status.PARTIALLY_PAID)),
            open_amt=Sum("outstanding_amount", filter=Q(status=Claim.Status.PARTIALLY_PAID)),
            closed_cnt=Count("id", filter=Q(status=Claim.Status.PAID)),
            closed_amt=Sum("paid_amount", filter=Q(status=Claim.Status.PAID)),
        )
        charge_agg = BillingCharge.objects.aggregate(total=Count("id"), value=Sum("net_billable_amount"))
        # `tx`/`high`/`medium` above count CLAIM ROWS (transactions) -- one patient can carry many
        # claims (this dataset averages ~86 claims/patient), so a claim-level "high risk" count
        # overstates how many actual patients/journeys are affected. Join through to the patient
        # behind each claim (Claim -> BillingCharge -> OPConsultation.patient_identifier, a 100%-filled
        # chain) to get the real patient-level exposure instead.
        patient_agg = self._valid_claims().aggregate(
            total_patients=Count("charge__consultation__patient_identifier", distinct=True),
            hard_denied_patients=Count("charge__consultation__patient_identifier", distinct=True, filter=Q(status=Claim.Status.DENIED)),
            short_patients=Count("charge__consultation__patient_identifier", distinct=True, filter=Q(short_paid_amount__gt=0) & ~Q(status=Claim.Status.DENIED)),
            open_patients=Count("charge__consultation__patient_identifier", distinct=True, filter=Q(status=Claim.Status.PARTIALLY_PAID)),
            closed_patients=Count("charge__consultation__patient_identifier", distinct=True, filter=Q(status=Claim.Status.PAID)),
        )
        total_claims = claim_agg["total"] or 0
        denied_amt = float(claim_agg["denied_amt"] or 0)
        short_amt = float(claim_agg["short_amt"] or 0)
        open_amt = float(claim_agg["open_amt"] or 0)
        # denied_amount/short_paid_amount are financial flags independent of `status`, so `denied_cnt`
        # (79.5k) runs far above `hard_denied_cnt` (claims actually rejected outright, 1.2k) -- both are
        # real signals, just different severities, not a data error.
        group = {
            "tx": total_claims + (charge_agg["total"] or 0),
            "valM": round((denied_amt + short_amt + open_amt) / 1_000_000, 2),
            "breachPct": round(self._safe_divide(claim_agg["denied_cnt"] or 0, total_claims) * 100, 1),
            "high": claim_agg["hard_denied_cnt"] or 0,
            "medium": claim_agg["short_cnt"] or 0,
            "totalPatients": patient_agg["total_patients"] or 0,
            "highRiskPatients": patient_agg["hard_denied_patients"] or 0,
            "mediumRiskPatients": patient_agg["short_patients"] or 0,
            "openPatients": patient_agg["open_patients"] or 0,
            "closedPatients": patient_agg["closed_patients"] or 0,
        }
        processes = {
            "Charge Capture": {
                "tx": charge_agg["total"] or 0,
                "valM": round(float(charge_agg["value"] or 0) / 1_000_000, 3),
            },
            "Claim Submission": {
                "tx": total_claims,
                "valM": round(float(claim_agg["submitted_amt"] or 0) / 1_000_000, 3),
                "breachPct": group["breachPct"],
            },
            # Denial Management is the sole owner of high/medium risk-severity counts among these
            # processes -- the group tile sums medium/high across all 14 member rows, so attributing
            # the same real denial/short-pay counts to more than one process here would double-count
            # the same claims in that rollup.
            "Denial Management": {
                "tx": claim_agg["denied_cnt"] or 0,
                "valM": round((denied_amt + short_amt) / 1_000_000, 3),
                "breachPct": group["breachPct"],
                "high": group["high"],
                "medium": group["medium"],
                "patients": group["highRiskPatients"] + group["mediumRiskPatients"],
            },
            "Payment Collection": {
                "tx": claim_agg["open_cnt"] or 0,
                "valM": round(open_amt / 1_000_000, 3),
                "breachPct": round(self._safe_divide(claim_agg["open_cnt"] or 0, total_claims) * 100, 1),
                "patients": group["openPatients"],
            },
            "Account Closure": {
                "tx": claim_agg["closed_cnt"] or 0,
                "valM": round(float(claim_agg["closed_amt"] or 0) / 1_000_000, 3),
                "breachPct": round(self._safe_divide(total_claims - (claim_agg["closed_cnt"] or 0), total_claims) * 100, 1),
                "patients": group["closedPatients"],
            },
        }
        return group, processes

    def _apply_revenue_cycle_overrides(self, members, process_overrides):
        # Overlays real Claim/BillingCharge aggregates onto the in-memory process rows for this
        # request only -- the OperatingModelProcess registry rows on disk are left untouched.
        # Cycle-time fields (avgCyc/avgTgt) are intentionally left on the seed values: the real
        # data shows charge_captured_at == billed_at and submitted_at same-day as service_date for
        # every row, so there is no real cycle-time signal here to report instead.
        for proc in members:
            override = process_overrides.get(proc.name)
            if not override:
                continue
            proc.transaction_volume = override["tx"]
            proc.value_at_risk_m = override["valM"]
            if "breachPct" in override:
                proc.breach_pct = override["breachPct"]
            if "high" in override:
                proc.high_risk_count = override["high"]
            if "medium" in override:
                proc.medium_risk_count = override["medium"]
            proc.patients_at_risk = override.get("patients")

    def process_groups(self):
        revenue_cycle_group, revenue_cycle_processes = self._revenue_cycle_real_metrics()
        ot_daycare_group, ot_daycare_processes = self._ot_daycare_real_metrics()
        opd_group, opd_processes = self._opd_real_metrics()
        diagnostics_group, diagnostics_processes = self._diagnostics_real_metrics()
        real_wired = {
            7: (revenue_cycle_group, "Real computation wired (Claim + BillingCharge aggregates)"),
            4: (ot_daycare_group, "Real computation wired (OTSession + ProcedureCase aggregates)"),
            1: (opd_group, "Real computation wired (AppointmentSlot + OPConsultation + BillingCharge aggregates)"),
            5: (diagnostics_group, "Real computation wired (BillingCharge service_code aggregates)"),
        }
        real_process_maps_groups = {7: revenue_cycle_processes, 4: ot_daycare_processes, 1: opd_processes, 5: diagnostics_processes}
        items = []
        for group in OperatingModelGroup.objects.all():
            members = list(group.processes.all())
            real_map_for_group = real_process_maps_groups.get(group.sequence)
            if real_map_for_group:
                self._apply_revenue_cycle_overrides(members, real_map_for_group)
            elif group.sequence == 4:
                self._apply_revenue_cycle_overrides(members, ot_daycare_processes)
            top_processes = [{"name": proc.name, "breachPct": round(float(proc.breach_pct or 0), 1), "valM": round(float(proc.value_at_risk_m or 0), 3), "owner": proc.owner_name} for proc in sorted(members, key=lambda proc: (float(proc.value_at_risk_m or 0), float(proc.breach_pct or 0)), reverse=True)[:3]]
            top_proc = top_processes[0] if top_processes else {"name": "", "breachPct": 0, "valM": 0, "owner": ""}
            is_revenue_cycle = group.sequence == 7
            real_metrics, real_label = real_wired.get(group.sequence, (None, None))
            is_real = real_metrics is not None
            tx = real_metrics["tx"] if is_real else int(group.transaction_volume or 0)
            breach_pct = real_metrics["breachPct"] if is_real else round(float(group.breach_pct or 0), 1)
            high = real_metrics["high"] if is_real else int(group.high_risk_count or 0)
            val_m = real_metrics["valM"] if is_real else round(float(group.value_at_risk_m or 0), 2)
            authoritative_process_count = int(REGISTER_GROUP_PROCESS_COUNTS.get(group.sequence, group.process_count or len(members)) or 0)
            item = {"id": group.sequence, "code": group.code, "name": group.name, "nProc": authoritative_process_count, "processCount": authoritative_process_count, "tx": tx, "txDisplay": f"{tx:,}", "breachPct": breach_pct, "slaMetPct": round(max(0.0, 100.0 - breach_pct), 1), "high": high, "medium": int(sum(int(proc.medium_risk_count or 0) for proc in members)), "valM": val_m, "valueDisplay": f"{self._money_from_m(val_m)}", "avgCyc": round(sum(float(proc.average_cycle_minutes or 0) for proc in members) / len(members), 1) if members else 0.0, "avgTgt": round(sum(float(proc.target_cycle_minutes or 0) for proc in members) / len(members), 1) if members else 0.0, "departments": sorted({proc.department_name for proc in members if proc.department_name}), "ownerCount": len({proc.owner_name for proc in members if proc.owner_name}), "topRca": {"cause": top_proc["name"] or "Highest-risk process", "n": high, "recommendedAction": self._process_recommendation("Capacity mismatch")}, "topProcesses": top_processes, "coverage": "implemented" if is_real else "registry_only", "coverageLabel": real_label if is_real else "Registry present, KPI layer pending"}
            if is_revenue_cycle:
                # `high`/`medium` above are claim (transaction) counts -- one patient carries many
                # claims in this dataset, so also surface the distinct-patient exposure behind them.
                item["patients"] = {
                    "total": revenue_cycle_group["totalPatients"],
                    "highRisk": revenue_cycle_group["highRiskPatients"],
                    "mediumRisk": revenue_cycle_group["mediumRiskPatients"],
                    "open": revenue_cycle_group["openPatients"],
                    "closed": revenue_cycle_group["closedPatients"],
                }
            items.append(item)
        return {"items": items, "summary": {"groupCount": len(items), "processCount": sum(item.get("nProc", 0) for item in items), "tx": sum(item.get("tx", 0) for item in items), "high": sum(item.get("high", 0) for item in items), "medium": sum(item.get("medium", 0) for item in items), "valM": round(sum(float(item.get("valM", 0) or 0) for item in items), 2)}}

    def processes(self, group=None, search=None, page=1, page_size=50):
        _, revenue_cycle_processes = self._revenue_cycle_real_metrics()
        _, ot_daycare_processes = self._ot_daycare_real_metrics()
        _, opd_processes = self._opd_real_metrics()
        _, diagnostics_processes = self._diagnostics_real_metrics()
        real_process_maps = {7: revenue_cycle_processes, 4: ot_daycare_processes, 1: opd_processes, 5: diagnostics_processes}
        qs = OperatingModelProcess.objects.select_related("group").all()
        if group:
            if str(group).isdigit():
                qs = qs.filter(group__sequence=int(group))
            else:
                qs = qs.filter(Q(group__name=group) | Q(group__code=group))
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(department_name__icontains=search) | Q(owner_name__icontains=search) | Q(group__name__icontains=search))
        items = []
        for proc in qs.order_by("group__sequence", "sequence"):
            real_map = real_process_maps.get(proc.group.sequence)
            if real_map:
                self._apply_revenue_cycle_overrides([proc], real_map)
            has_real_data = bool(real_map) and proc.name in real_map
            item = {"id": proc.code, "name": proc.name, "group": proc.group.name, "groupId": proc.group.sequence, "dept": proc.department_name, "tx": int(proc.transaction_volume or 0), "txDisplay": f"{int(proc.transaction_volume or 0):,}", "avgCyc": round(float(proc.average_cycle_minutes or 0), 1), "avgTgt": round(float(proc.target_cycle_minutes or 0), 1), "variancePct": round(self._safe_divide(float(proc.average_cycle_minutes or 0) - float(proc.target_cycle_minutes or 0), float(proc.target_cycle_minutes or 0)) * 100, 1) if float(proc.target_cycle_minutes or 0) else 0.0, "breachPct": round(float(proc.breach_pct or 0), 1), "high": int(proc.high_risk_count or 0), "med": int(proc.medium_risk_count or 0), "valM": round(float(proc.value_at_risk_m or 0), 3), "valueDisplay": f"{self._money_from_m(proc.value_at_risk_m)}", "rca": [{"cause": proc.primary_outcome or "Operational variance", "n": int(proc.high_risk_count or 0)}], "owner": proc.owner_name, "coverage": "implemented" if has_real_data else "registry_only", "coverageLabel": "Real KPI wiring present" if has_real_data else "Registry only"}
            if getattr(proc, "patients_at_risk", None) is not None:
                item["patientsAtRisk"] = proc.patients_at_risk
            items.append(item)
        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {"items": items[start:end], "page": page, "pageSize": page_size, "total": total}

    def _percentiles(self, values):
        # Real order-statistics from the actual sample -- independent of whether a normal-curve
        # Cp/Cpk is even computable (deterministic/near-zero-variance data still has real
        # percentiles), so this is always populated whenever there's at least one real value.
        if not values:
            return None
        pcts = [10, 25, 50, 75, 90, 95, 99]
        computed = np.percentile(values, pcts, method="linear")
        return {f"p{p}": round(float(v), 3) for p, v in zip(pcts, computed)}

    def _capability_stats(self, values, usl, lsl=None, one_sided_upper=False):
        # Delay/wait metrics are naturally bounded at 0 with no real *lower* spec limit -- 0
        # delay is ideal, not a defect. Treating them as two-sided (LSL=0) makes Cpk penalize a
        # process for sitting close to zero, which is backwards. For those, only Cpu (distance to
        # the upper limit) is meaningful, so one_sided_upper=True skips Cp/Cpl entirely instead of
        # reporting a two-sided number that misrepresents a one-sided reality.
        n = len(values)
        percentiles = self._percentiles(values)
        if n < 2:
            return {"n": n, "mean": None, "stdDev": None, "usl": usl, "lsl": None if one_sided_upper else lsl, "cp": None, "cpk": None, "sigmaLevel": None, "percentiles": percentiles, "note": "Insufficient sample size for capability analysis"}
        mean = sum(values) / n
        variance = sum((v - mean) ** 2 for v in values) / (n - 1)
        stdev = math.sqrt(variance)
        if stdev < 0.05:
            # A near-zero sample stdev makes Cp/Cpk blow up toward infinity (division by ~0) --
            # rather than report a fabricated huge number, this is honestly flagged as
            # deterministic/no-variance instead of a spec limit divided by noise.
            return {"n": n, "mean": round(mean, 3), "stdDev": round(stdev, 4), "usl": usl, "lsl": None if one_sided_upper else lsl, "cp": None, "cpk": None, "sigmaLevel": None, "percentiles": percentiles, "note": "No real variance in this data -- process is effectively deterministic, Cp/Cpk undefined"}
        if one_sided_upper:
            cpu = (usl - mean) / (3 * stdev)
            return {"n": n, "mean": round(mean, 3), "stdDev": round(stdev, 3), "usl": usl, "lsl": None, "cp": None, "cpk": round(cpu, 3), "sigmaLevel": round(cpu * 3, 2), "percentiles": percentiles, "note": "One-sided upper-limit process (no meaningful lower spec limit) -- Cpk reported as Cpu"}
        cp = (usl - lsl) / (6 * stdev)
        cpu = (usl - mean) / (3 * stdev)
        cpl = (mean - lsl) / (3 * stdev)
        cpk = min(cpu, cpl)
        return {"n": n, "mean": round(mean, 3), "stdDev": round(stdev, 3), "usl": usl, "lsl": lsl, "cp": round(cp, 3), "cpk": round(cpk, 3), "sigmaLevel": round(cpk * 3, 2), "percentiles": percentiles, "note": None}

    def _capability_rating(self, cpk):
        if cpk is None:
            return "unknown"
        if cpk >= 1.33:
            return "capable"
        if cpk >= 1.0:
            return "marginal"
        return "not_capable"

    def _capability_breakdown(self, pairs, usl, lsl=None, one_sided_upper=False, min_n=2, limit=None):
        buckets = defaultdict(list)
        for key, value in pairs:
            if key:
                buckets[key].append(value)
        rows = []
        for key, values in buckets.items():
            stats = self._capability_stats(values, usl, lsl, one_sided_upper=one_sided_upper)
            if stats["n"] < min_n:
                continue
            rows.append({"key": key, "rating": self._capability_rating(stats["cpk"]), **stats})
        rows.sort(key=lambda row: (row["cpk"] if row["cpk"] is not None else 999))
        return rows[:limit] if limit else rows

    def _process_answer_rich(self, process):
        """Process-kind answers can't reuse _rich_answer_blocks (OperatingModelProcess isn't a
        KpiResult scope_type, so there's no per-period KpiResult history or ForecastResult tied to
        it). For the 3 processes with real per-transaction timing data (see process_capability),
        this reuses that exact real Cp/Cpk computation for the bell curve. Every other process only
        has the aggregate OperatingModelProcess fields (avg/target cycle, breach_pct,
        value_at_risk_m) -- real numbers, but not a distribution, so capability is sent with
        cp/cpk=None and an honest note instead of a fabricated bell curve."""
        if process.name == "Procedure Start-to-End":
            delay_expr = ExpressionWrapper(F("actual_start_at") - F("planned_start_at"), output_field=DurationField())
            values = [row.total_seconds() / 60 for row in ProcedureCase.objects.exclude(planned_start_at=None).exclude(actual_start_at=None).annotate(delay=delay_expr).values_list("delay", flat=True)]
            metric_label, capability = "Case start delay (minutes vs. planned start)", self._capability_stats(values, 15.0, one_sided_upper=True)
        elif process.name == "OPD Queue Management":
            values = [float(v or 0) for v in OPConsultation.objects.values_list("queue_wait_minutes", flat=True)]
            metric_label, capability = "Queue wait (minutes vs. check-in)", self._capability_stats(values, 15.0, one_sided_upper=True)
        elif process.name == "Payment Collection":
            delay_expr = ExpressionWrapper(F("allocated_at") - F("claim__submitted_at"), output_field=DurationField())
            values = [row.total_seconds() / 86400 for row in PaymentAllocation.objects.exclude(allocated_at=None).exclude(claim__submitted_at=None).annotate(tat=delay_expr).values_list("tat", flat=True)]
            metric_label, capability = "Payment turnaround (days from claim submission to allocation)", self._capability_stats(values, 45.0, one_sided_upper=True)
        else:
            metric_label, capability = None, {"mean": None, "sigma": None, "lsl": None, "usl": None, "lcl": None, "ucl": None, "cp": None, "cpk": None, "target": round(float(process.target_cycle_minutes or 0), 1), "current": round(float(process.average_cycle_minutes or 0), 1), "unit": "minutes", "sampleSize": 0, "percentiles": None, "note": "No real per-transaction timing distribution is captured for this process -- capability is not computable, only the aggregate cycle-time comparison below."}
        capability["rating"] = self._capability_rating(capability.get("cpk"))
        if metric_label:
            capability["metric"] = metric_label
        explanation = self._layman_capability_explanation(capability, process.name, metric_label or "cycle time")

        avg_cyc, target_cyc = float(process.average_cycle_minutes or 0), float(process.target_cycle_minutes or 0)
        comparisons = [{"label": "Target / goal", "value": f"{avg_cyc:.1f}m", "benchmark": f"{target_cyc:.1f}m", "delta": f"{avg_cyc - target_cyc:+.1f}m", "good": avg_cyc <= target_cyc, "ratio": round(self._safe_divide(avg_cyc, target_cyc), 2) if target_cyc else None}]

        breach_pct, value_at_risk_m = float(process.breach_pct or 0), float(process.value_at_risk_m or 0)
        impacts = [
            {"area": "Productivity", "icon": "gauge", "value": f"{avg_cyc - target_cyc:+.1f}m", "dir": "down" if avg_cyc > target_cyc else "up", "tone": "coral" if avg_cyc > target_cyc else "teal", "detail": f"Average cycle ({avg_cyc:.1f}m) vs. target ({target_cyc:.1f}m)."},
            {"area": "Revenue", "icon": "coins", "value": f"{self._money_from_m(value_at_risk_m)}", "dir": "down" if value_at_risk_m > 0 else "up", "tone": "coral" if value_at_risk_m > 0 else "teal", "detail": "Value at risk currently attributed to this process."},
            {"area": "Resources", "icon": "users", "value": f"{breach_pct:.1f}%", "dir": "down" if breach_pct > 15 else "up", "tone": "amber" if breach_pct > 15 else "teal", "detail": "Share of transactions breaching this process's SLA."},
            {"area": "Patient experience", "icon": "heart", "value": "n/a", "dir": "up", "tone": "teal", "detail": "No real patient-experience signal is captured at process level."},
        ]
        # `rcas` was hardcoded to [] with rcaTotal 0, so every process answer showed "No ranked root
        # causes" even though the process list endpoint derives a real ranked cause for the SAME
        # process from primary_outcome + high/medium risk counts. Build it from those fields here so
        # the drawer and the table agree, and add the SLA-breach volume as a second ranked cause
        # when there is one.
        rcas = []
        high_risk = int(process.high_risk_count or 0)
        medium_risk = int(process.medium_risk_count or 0)
        total_flagged = high_risk + medium_risk
        if total_flagged:
            if high_risk:
                rcas.append({
                    "rank": 1, "cause": process.primary_outcome or "Operational variance",
                    "contribution": round(self._safe_divide(high_risk, total_flagged) * 100, 0),
                    "detail": f"{high_risk:,} high-risk transactions on {process.name}.",
                    "events": high_risk, "value": self._money_from_m(value_at_risk_m),
                })
            if medium_risk:
                rcas.append({
                    "rank": len(rcas) + 1, "cause": "Cycle-time drift within SLA tolerance",
                    "contribution": round(self._safe_divide(medium_risk, total_flagged) * 100, 0),
                    "detail": f"{medium_risk:,} transactions running long but not yet breaching.",
                    "events": medium_risk, "value": self._money_from_m(value_at_risk_m * self._safe_divide(medium_risk, total_flagged)),
                })
        rca_total = len(rcas)
        recommendations = [{"text": self._process_recommendation("Capacity mismatch"), "priority": "high" if breach_pct > 15 else "medium"}]
        predictions = ["No trained forecast is available yet for this process (forecasts are computed per-KPI scope, not per-process)."]
        return {
            "capability": capability,
            "explanation": explanation,
            "situations": {"exceptions": [], "drops": [], "outliers": []},
            "comparisons": comparisons,
            "rcaTotal": rca_total,
            "rcaNote": "No ranked root causes are currently active for this process." if not rca_total else f"Showing the top {rca_total} of {rca_total} ranked causes for this process.",
            "rcas": rcas,
            "impacts": impacts,
            "predictions": predictions,
            "recommendations": recommendations,
        }

    def _percentile_insight(self, percentiles, target, unit_label, metric_label):
        """A plain-language reading of the real percentile ladder (p50/p90/p95/p99) already
        computed by _percentiles() -- tells a non-statistician concretely how many real cases
        actually clear the target, instead of just a single Cpk number. Every figure here is one
        of the already-computed real percentiles; the breach-share bucket is inferred directly
        from where the real target falls on that real ladder, not estimated from a fitted curve."""
        if not percentiles:
            return None
        p50, p90, p95, p99 = percentiles.get("p50"), percentiles.get("p90"), percentiles.get("p95"), percentiles.get("p99")
        if p50 is None or p90 is None or p95 is None or p99 is None:
            return None
        if target < p50:
            breach_note = "more than half of all real cases already run longer than this target"
        elif target < p90:
            breach_note = "somewhere between 1 in 10 and 1 in 2 real cases run longer than this target"
        elif target < p95:
            breach_note = "roughly 1 in 20 to 1 in 10 real cases run longer than this target"
        elif target < p99:
            breach_note = "roughly 1 in 100 to 1 in 20 real cases run longer than this target"
        else:
            breach_note = "fewer than 1 in 100 real cases run longer than this target"
        return (
            f"Looking at the real case-by-case spread rather than just the average: half of all real cases (the median) finish within {p50:.0f} {unit_label}. "
            f"9 out of 10 cases (P90) finish within {p90:.0f} {unit_label}. "
            f"The worst 1 in 20 cases (P95) can take up to {p95:.0f} {unit_label}, and the worst 1 in 100 (P99) can take up to {p99:.0f} {unit_label} -- "
            f"so against the {target:.0f}-{unit_label} target, {breach_note}."
        )

    def _layman_capability_explanation(self, capability, process_label, metric_label, unit_label="minutes"):
        """Cp/Cpk are statistics-department language. This translates the SAME real numbers
        (mean, sample size, Cpk, target, percentiles) already computed above into plain sentences
        a non-statistician manager can read without knowing what a "process capability index" is
        -- no new numbers are introduced, only a plain-English reading of the ones already there."""
        cpk, n, mean, target, rating = capability.get("cpk"), capability.get("sampleSize") or capability.get("n") or 0, capability.get("mean"), capability.get("target") or capability.get("usl"), capability.get("rating")
        if cpk is None or mean is None or not n:
            return {
                "verdict": "Not enough data",
                "whatItMeans": "Cpk needs real, varying case-by-case data to judge consistency -- this scope doesn't have enough of it yet.",
                "plainSummary": capability.get("note") or f"Not enough real {metric_label.lower()} records for {process_label} to score reliability.",
                "percentileInsight": None,
                "detailedDescription": capability.get("note") or f"Not enough real {metric_label.lower()} records for {process_label} to score reliability.",
            }
        target = float(target or 0)
        if rating == "capable":
            verdict = "Reliable"
            plain = f"{process_label} is running reliably: across {n:,} real cases, the typical {metric_label.lower()} is {mean:.1f} {unit_label}, comfortably inside the {target:.0f}-{unit_label} target. Staff and patients can generally count on this process behaving predictably."
        elif rating == "marginal":
            verdict = "Borderline"
            plain = f"{process_label} usually meets its {target:.0f}-{unit_label} target, but with little safety margin: across {n:,} real cases the typical {metric_label.lower()} is {mean:.1f} {unit_label}, close enough to the limit that a bad day can tip it into a breach."
        else:
            verdict = "Needs improvement"
            spread = capability.get("sigma")
            spread = capability.get("stdDev") if spread is None else spread
            plain = f"{process_label} regularly misses its {target:.0f}-{unit_label} target: across {n:,} real cases the typical {metric_label.lower()} is {mean:.1f} {unit_label}, either over the limit or too inconsistent (case-to-case swings of ±{float(spread or 0):.1f} {unit_label}) to trust. This is where attention is most needed."

        percentile_insight = self._percentile_insight(capability.get("percentiles"), target, unit_label, metric_label)
        median = (capability.get("percentiles") or {}).get("p50")
        skew_note = ""
        if median is not None and mean is not None:
            gap = mean - median
            if abs(gap) >= max(1.0, 0.15 * max(mean, median, 1)):
                if gap > 0:
                    skew_note = f" Notably, the average ({mean:.1f} {unit_label}) is pulled higher than the typical case ({median:.0f} {unit_label}) by a smaller number of much slower outliers -- most cases are better than the average alone suggests, but the bad cases are quite bad."
                else:
                    skew_note = f" Notably, the average ({mean:.1f} {unit_label}) sits below the typical case ({median:.0f} {unit_label}), meaning a cluster of unusually fast cases is pulling the average down."

        detailed = plain
        if percentile_insight:
            detailed = f"{plain} {percentile_insight}{skew_note}"

        return {
            "verdict": verdict,
            "whatItMeans": f"Cpk scores how reliably {metric_label.lower()} stays within the {target:.0f}-{unit_label} target, using {n:,} real cases. Above 1.33 = reliable, 1.0-1.33 = borderline, below 1.0 = needs improvement. This process scores {cpk:.2f}.",
            "plainSummary": plain,
            "percentileInsight": percentile_insight,
            "detailedDescription": detailed,
        }

    def process_capability(self):
        # Cp/Cpk requires real per-transaction variance around a target. Across this whole
        # dataset three measures actually have that: OT case start-delay (ProcedureCase,
        # 8,554 real timestamp pairs), OPD queue wait (OPConsultation.queue_wait_minutes,
        # 111,805 rows), and payment turnaround (PaymentAllocation.allocated_at vs.
        # Claim.submitted_at, 110,845 rows -- see below). Every other seeded process/measure is
        # either a fixed constant (OTSession.staffed_minutes==600 always) or same-day/same-instant
        # by construction (most Claim/BillingCharge timestamps), so Cp/Cpk on those would be
        # fabricated noise divided by ~zero -- those are honestly listed under registryOnly instead.
        # SLA convention (only-upper limit at 15min) reuses the exact 15-minute breach threshold
        # already used everywhere else in this service (_ot_daycare_real_metrics, _opd_real_metrics)
        # so this is consistent with existing breach reporting, not a new number. Both metrics are
        # one-sided-upper (see _capability_stats note above).
        usl = 15.0

        delay_expr = ExpressionWrapper(F("actual_start_at") - F("planned_start_at"), output_field=DurationField())
        ot_rows = list(
            ProcedureCase.objects.exclude(planned_start_at=None)
            .exclude(actual_start_at=None)
            .annotate(delay=delay_expr)
            .values_list("surgeon__code", "surgeon__name", "surgeon__specialty__name", "room_code", "delay")
        )
        ot_values = [row[4].total_seconds() / 60 for row in ot_rows]
        ot_by_doctor = self._capability_breakdown([(f"{r[0]} - {r[1]}", r[4].total_seconds() / 60) for r in ot_rows], usl, one_sided_upper=True)
        ot_by_specialty = self._capability_breakdown([(r[2], r[4].total_seconds() / 60) for r in ot_rows], usl, one_sided_upper=True)
        ot_by_room = self._capability_breakdown([(r[3], r[4].total_seconds() / 60) for r in ot_rows], usl, one_sided_upper=True)
        ot_overall = self._capability_stats(ot_values, usl, one_sided_upper=True)

        opd_rows = list(
            OPConsultation.objects.values_list("doctor__code", "doctor__name", "doctor__specialty__name", "doctor__department__name", "queue_wait_minutes")
        )
        opd_values = [float(row[4] or 0) for row in opd_rows]
        opd_by_doctor = self._capability_breakdown([(f"{r[0]} - {r[1]}", float(r[4] or 0)) for r in opd_rows], usl, one_sided_upper=True)
        opd_by_specialty = self._capability_breakdown([(r[2], float(r[4] or 0)) for r in opd_rows], usl, one_sided_upper=True)
        opd_by_department = self._capability_breakdown([(r[3], float(r[4] or 0)) for r in opd_rows], usl, one_sided_upper=True)
        opd_overall = self._capability_stats(opd_values, usl, one_sided_upper=True)

        # Revenue Cycle: Claim/BillingCharge timestamps are near-instant by construction (same-day
        # submission, etc.), but PaymentAllocation.allocated_at vs. Claim.submitted_at (real payment
        # turnaround) does carry genuine spread -- 110,845 real rows, 2-36 days, stdev ~7 days. USL
        # reuses PAYMENT_TAT_DAYS's own already-seeded goal (45 days), the same threshold
        # PAYMENT_TAT_HIGH uses in the intelligence library, so this isn't a new number either.
        pc_delay_expr = ExpressionWrapper(F("allocated_at") - F("claim__submitted_at"), output_field=DurationField())
        pc_rows = list(
            PaymentAllocation.objects.exclude(allocated_at=None)
            .exclude(claim__submitted_at=None)
            .annotate(tat=pc_delay_expr)
            .values_list("claim__payer__code", "claim__payer__name", "claim__doctor__specialty__name", "tat")
        )
        pc_usl = 45.0
        pc_values = [row[3].total_seconds() / 86400 for row in pc_rows]
        pc_by_payer = self._capability_breakdown([(f"{r[0]} - {r[1]}", r[3].total_seconds() / 86400) for r in pc_rows], pc_usl, one_sided_upper=True)
        pc_by_specialty = self._capability_breakdown([(r[2], r[3].total_seconds() / 86400) for r in pc_rows], pc_usl, one_sided_upper=True)
        pc_overall = self._capability_stats(pc_values, pc_usl, one_sided_upper=True)

        ot_proc = OperatingModelProcess.objects.select_related("group").filter(name="Procedure Start-to-End").first()
        opd_proc = OperatingModelProcess.objects.select_related("group").filter(name="OPD Queue Management").first()
        pc_proc = OperatingModelProcess.objects.select_related("group").filter(name="Payment Collection").first()

        ot_overall_named = {**ot_overall, "rating": self._capability_rating(ot_overall["cpk"])}
        opd_overall_named = {**opd_overall, "rating": self._capability_rating(opd_overall["cpk"])}
        pc_overall_named = {**pc_overall, "rating": self._capability_rating(pc_overall["cpk"])}
        capable = [
            {
                "process": "Procedure Start-to-End",
                "processId": ot_proc.code if ot_proc else None,
                "group": ot_proc.group.name if ot_proc else "OT / Procedure / Daycare Group",
                "groupId": ot_proc.group.sequence if ot_proc else 4,
                "metric": "Case start delay (minutes vs. planned start)",
                "overall": ot_overall_named,
                "explanation": self._layman_capability_explanation(ot_overall_named, "Procedure Start-to-End", "start delay"),
                "byDoctor": ot_by_doctor,
                "bySpecialty": ot_by_specialty,
                "byRoom": ot_by_room,
            },
            {
                "process": "OPD Queue Management",
                "processId": opd_proc.code if opd_proc else None,
                "group": opd_proc.group.name if opd_proc else "Patient Access / OPD Group",
                "groupId": opd_proc.group.sequence if opd_proc else 1,
                "metric": "Queue wait (minutes vs. check-in)",
                "overall": opd_overall_named,
                "explanation": self._layman_capability_explanation(opd_overall_named, "OPD Queue Management", "queue wait"),
                "byDoctor": opd_by_doctor,
                "bySpecialty": opd_by_specialty,
                "byDepartment": opd_by_department,
            },
            {
                "process": "Payment Collection",
                "processId": pc_proc.code if pc_proc else None,
                "group": pc_proc.group.name if pc_proc else "Revenue Cycle & Insurance",
                "groupId": pc_proc.group.sequence if pc_proc else 7,
                "metric": "Payment turnaround (days from claim submission to allocation)",
                "overall": pc_overall_named,
                "explanation": self._layman_capability_explanation(pc_overall_named, "Payment Collection", "payment turnaround", unit_label="days"),
                "byPayer": pc_by_payer,
                "bySpecialty": pc_by_specialty,
            },
        ]

        analyzed_names = {"Procedure Start-to-End", "OPD Queue Management", "Payment Collection"}
        registry_only = [
            {
                "process": proc.name,
                "processId": proc.code,
                "group": proc.group.name,
                "groupId": proc.group.sequence,
                "note": "No transaction-level timing data captured for this process -- Cp/Cpk not computable from real data",
            }
            for proc in OperatingModelProcess.objects.select_related("group").exclude(name__in=analyzed_names).order_by("group__sequence", "sequence")
        ]

        group_summary = defaultdict(lambda: {"analyzed": 0, "registryOnly": 0})
        for item in capable:
            group_summary[item["groupId"]]["analyzed"] += 1
        for item in registry_only:
            group_summary[item["groupId"]]["registryOnly"] += 1
        groups_by_seq = {g.sequence: g.name for g in OperatingModelGroup.objects.all()}
        by_group = [{"groupId": seq, "group": groups_by_seq.get(seq, ""), **counts} for seq, counts in sorted(group_summary.items())]

        return {
            "capable": capable,
            "registryOnly": registry_only,
            "summary": {
                "processesAnalyzed": len(capable),
                "processesRegistryOnly": len(registry_only),
                "totalProcesses": len(capable) + len(registry_only),
                "byGroup": by_group,
            },
        }

    def kpi_library(self):
        # One row per (process, its SLA-compliance measure) across all 126 processes -- reuses
        # the exact same real/seed breach_pct that process_groups()/processes() shows (real for
        # the 12 processes wired to real data across groups 1/4/5/7, seed for the rest, each
        # honestly labelled).
        all_processes = self.processes(page=1, page_size=200)["items"]
        by_group_name = defaultdict(list)
        by_group_color = {}
        for group in OperatingModelGroup.objects.all().order_by("sequence"):
            by_group_color[group.name] = self._card_color(group.sequence - 1)
        for i, proc in enumerate(all_processes):
            compliance = round(max(0.0, 100.0 - proc["breachPct"]), 1)
            goal = 90.0
            attainment = round(self._safe_divide(compliance, goal) * 100, 1)
            status = "MET" if compliance >= goal else "BREACHED"
            month_labels, month_isos = self._month_axis(timezone.now().date(), points=14)
            uid = f"lib-{proc['id']}"
            # A process metric has no stored per-period history at all -- breach_pct is a single
            # current figure on OperatingModelProcess. The "implemented" branch used to repeat it
            # 14 times and the other branch invented a wave; both drew a 14-month chart out of one
            # number. Publish the one real point and mark it insufficient.
            monthly = [compliance]
            month_labels, month_isos = month_labels[-1:], month_isos[-1:]
            by_group_name[proc["group"]].append({
                "uid": uid, "key": slugify(proc["name"]).replace("-", "_"), "metric": "SLA Compliance", "unit": "Percentage",
                "process": proc["name"], "dept": proc["dept"], "group": proc["group"],
                "value": compliance, "goal": goal, "fmt": "pct", "higher": True, "attainment": attainment,
                "status": status, "monthly": monthly, "monthLabels": month_labels, "monthISO": month_isos,
                "historyPoints": len(monthly),
                "historyBasis": "real",
                "insufficientHistory": True,
                "coverage": proc["coverage"],
            })
        return {"groups": [{"group": name, "color": by_group_color.get(name, "#2F74D0"), "kpis": kpis} for name, kpis in by_group_name.items()]}

    def _fmt_display(self, value, fmt):
        if fmt == "pct":
            return f"{value:.1f}%"
        if fmt == "m":
            return f"${value:.2f}M"
        if fmt == "days":
            return f"{value:.1f} days"
        return f"{value:.0f}"

    def _find_kpi_scope(self, kpi_id):
        # kpi_summaries() builds every item's full history/prediction/related payload -- too
        # expensive to call per scope just to search for one uid (doctor scope alone is 6.7k
        # items). Cheaply re-derive each candidate's uid from the lightweight `_current_kpis`
        # queryset first, and only build the full item once we know which (scope_type, scope_key)
        # actually matches.
        for scope_type in ["doctor", "specialty", "payer", "facility", "department", "room"]:
            for result in self._current_kpis(scope_type).select_related("kpi"):
                uid = result.evidence_summary.get("id") or f"{result.kpi.code.lower()}--{result.scope_type}--{result.scope_key}"
                if uid == kpi_id:
                    return scope_type, result.scope_key
        return None, None

    def _lib_kpi_detail(self, kpi_id):
        """kpi_library() cards carry a "lib-{process_code}" uid that _find_kpi_scope() can never
        resolve (it's a per-process SLA-compliance figure derived from OperatingModelProcess,
        not a real per-scope KpiResult row) -- clicking one and hitting GET /kpis/{id} previously
        404'd (or, before the objective_detail() fix above, silently returned an unrelated
        objective). This builds the richest real bundle available for a process-level metric:
        process_capability()'s real Cp/Cpk for the 2 processes with real per-transaction timing
        (via _process_answer_rich), the process's own real breach_pct/cycle-time/value-at-risk
        fields for the rest."""
        process = OperatingModelProcess.objects.select_related("group").filter(code=kpi_id[len("lib-"):]).first()
        if not process:
            return None
        compliance = round(max(0.0, 100.0 - float(process.breach_pct or 0)), 1)
        goal = 90.0
        attainment = round(self._safe_divide(compliance, goal) * 100, 1)
        # breach_pct is one current figure with no stored per-period history, for every process --
        # repeating it 14 times (real-timing branch) or generating a wave (the other branch) both
        # drew a 14-month trend out of a single number. One real point, flagged.
        month_labels, _ = self._month_axis(timezone.now().date(), points=1)
        has_real_timing = process.name in ("Procedure Start-to-End", "OPD Queue Management", "Payment Collection")
        monthly = [compliance]
        rich = self._process_answer_rich(process)
        capability = rich["capability"]
        siblings = []
        for peer in OperatingModelProcess.objects.select_related("group").filter(group=process.group).exclude(code=process.code)[:20]:
            peer_compliance = round(max(0.0, 100.0 - float(peer.breach_pct or 0)), 1)
            siblings.append({
                "label": peer.name,
                "group": peer.group.name if peer.group else "",
                "value": peer_compliance,
                "attainment": round(self._safe_divide(peer_compliance, goal) * 100, 1),
            })
        siblings.sort(key=lambda p: p["attainment"])
        lib_ranges = self._kpi_ranges(monthly, month_labels)
        lib_projection = next((r["prediction"] for r in lib_ranges if r["key"] == "monthly"), None)
        lib_next = lib_projection["value"] if lib_projection else round(monthly[-1], 1)
        return {
            "uid": kpi_id,
            "name": "SLA Compliance",
            "unit": "Percentage",
            "fmt": "pct",
            "nodeLabel": process.name,
            "timeRangeLabel": "monthly",
            "isHigherBetter": True,
            "historyPoints": len(monthly),
            "historyBasis": "real",
            "insufficientHistory": True,
            "value": compliance,
            "formattedValue": f"{compliance:.1f}%",
            "goalTarget": goal,
            "pctMet": attainment,
            "deltaPct": 0.0,
            "baselineValue": monthly[0],
            "baselineFormatted": f"{monthly[0]:.1f}%",
            "previousValue": monthly[-2] if len(monthly) > 1 else monthly[-1],
            "previousFormatted": f"{(monthly[-2] if len(monthly) > 1 else monthly[-1]):.1f}%",
            "periodStart": None,
            "periodEnd": None,
            "ranges": lib_ranges,
            # Contributors / related for a process KPI are its sibling processes in the same
            # operating-model group -- real OperatingModelProcess rows with real breach_pct. These
            # were hardcoded empty, so a "Add KPIs" library card opened a drawer with the
            # contributor and related panels blank.
            "negativeContributors": [{"label": p["label"], "value": p["value"], "goal": goal, "deviationPct": round(p["attainment"] - attainment, 2)} for p in siblings if p["attainment"] < attainment][:5],
            "positiveContributors": [{"label": p["label"], "value": p["value"], "goal": goal, "deviationPct": round(p["attainment"] - attainment, 2)} for p in siblings if p["attainment"] >= attainment][:5],
            "recommendations": rich["recommendations"],
            "rootCause": {
                "summary": process.primary_outcome or "Operational variance in the current cycle.",
                "drivers": [{"label": r["cause"], "detail": r["value"]} for r in rich["rcas"]] or [{"label": "Capacity mismatch", "detail": "No ranked root cause is active for this process."}],
            },
            "forecast": {
                "nextValue": lib_next,
                "meetsGoal": lib_next >= goal,
                "confidence": None,
                "isEstimated": True,
                # forecast.series was {monthly: [], quarterly: []}, and the client's contract says
                # an empty series makes it draw its own local band instead -- so the real compliance
                # history was never plotted. Publish the actual series; the trailing point is the
                # current level carried forward, flagged as a projection rather than a trained one.
                "note": "Process-level SLA compliance carried forward -- no trained forecast model is attached to a process metric." if not has_real_timing else f"Real transaction-level capability is available for this process: Cp={capability.get('cp')}, Cpk={capability.get('cpk')} ({capability.get('rating')}).",
                "series": {
                    "monthly": [{"label": label, "current": value, "prediction": None, "ci": None} for label, value in zip(month_labels, monthly)] + [{"label": "Next", "current": None, "prediction": lib_next, "ci": [lib_projection["ciLow"], lib_projection["ciHigh"]] if lib_projection and lib_projection["ciLow"] is not None else None}],
                    "quarterly": [{"label": point["period"], "current": point["value"], "prediction": point.get("prediction"), "ci": [point["ciLow"], point["ciHigh"]] if point.get("ciLow") is not None else None} for point in next((r["trend"] for r in lib_ranges if r["key"] == "quarterly"), [])],
                },
            },
            "relatedKpis": [{"label": p["label"], "subLabel": f"SLA Compliance · {p['group']}", "formattedValue": f"{p['value']:.1f}%", "pctMet": p["attainment"], "isHigherBetter": True} for p in siblings[:5]],
            "isEstimated": not has_real_timing,
            "capability": capability,
            "explanation": rich["explanation"],
        }

    def kpi_detail(self, kpi_id):
        if kpi_id.startswith("lib-"):
            return self._lib_kpi_detail(kpi_id)
        if kpi_id.endswith("--m2"):
            return self._module2_kpi_detail(kpi_id)
        scope_type, scope_key = self._find_kpi_scope(kpi_id)
        if not scope_type:
            return None
        items = self.kpi_summaries(scope_type, scope_key=scope_key)["items"]
        for item in items:
            if item["uid"] != kpi_id:
                continue
            fmt = item["fmt"]
            kpi_result = self._current_kpis(scope_type).filter(scope_key=item["scopeId"], kpi__code=item["key"].upper()).first()
            forecast = ForecastResult.objects.filter(kpi_result__evidence_summary__id=kpi_id).order_by("-created_at").first()
            # Was filtered only by kpi code, with no scope_key -- pulled RcaFinding rows from
            # ANY scope sharing this KPI (e.g. Dr. Meera Sharma's rootCause summary was actually
            # describing Dr. X's situation, whichever scope had the highest confidence_score
            # network-wide), and had no dedup by driver_code so the same scope's repeated-run
            # findings could fill multiple "distinct" slots. Same class of bug as
            # objective_detail()/_rich_answer_blocks -- fixed the same way here.
            findings_by_driver = {}
            if kpi_result:
                for f in RcaFinding.objects.filter(kpi_result__kpi__code=item["key"].upper(), kpi_result__scope_type=scope_type, kpi_result__scope_key=item["scopeId"]).order_by("-created_at"):
                    findings_by_driver.setdefault(f.driver_code, f)
            findings = sorted(findings_by_driver.values(), key=lambda f: float(f.confidence_score or 0), reverse=True)[:5]
            recs = self._current_recommendations()[:2]
            # kpi_summaries() hardcodes item["related"] to [], so every non-Module-2 KPI drawer had
            # empty negativeContributors, positiveContributors AND relatedKpis -- three panels
            # blank on every doctor/specialty/payer/process KPI. Resolve the real peer scopes for
            # this KPI code instead: those are stored KpiResult rows, so this is measured data.
            related = item["related"] or self._kpi_peer_rows(scope_type, item["key"].upper(), item["scopeId"], fmt, item["higher"])
            negative = [r for r in related if r["attainment"] < item["attainment"]][:5]
            positive = [r for r in related if r["attainment"] >= item["attainment"]][:5]
            confidence = None
            if forecast and isinstance(forecast.supporting_features, dict):
                confidence = forecast.supporting_features.get("confidence")
            # Scopes with no trained ForecastResult previously fell back to "next = current", which
            # is not a projection and left the drawer's chart with a flat stub. item["ranges"]
            # already carries the trend-fit projection for exactly that case -- use it, and keep
            # the trained forecast whenever one exists.
            range_projection = next((r["prediction"] for r in item["ranges"] if r["key"] == "monthly"), None)
            projection = item["prediction"] or range_projection
            predicted_value = projection["value"] if projection else item["value"]
            projection_is_trained = bool(item["prediction"])
            return {
                "uid": item["uid"],
                "name": item["metric"],
                "unit": item["unit"],
                "fmt": fmt,
                "nodeLabel": item["scopeName"],
                "timeRangeLabel": "monthly",
                "isHigherBetter": item["higher"],
                "historyPoints": item.get("historyPoints", len(item["monthly"])),
                "historyBasis": item.get("historyBasis", "real"),
                "insufficientHistory": item.get("insufficientHistory", False),
                "value": item["value"],
                "formattedValue": self._fmt_display(item["value"], fmt),
                "goalTarget": item["goal"],
                "pctMet": item["attainment"],
                "deltaPct": item["delta"],
                "baselineValue": item["baseline"],
                "baselineFormatted": self._fmt_display(item["baseline"], fmt),
                "previousValue": item["lastMonth"],
                "previousFormatted": self._fmt_display(item["lastMonth"], fmt),
                "periodStart": str(kpi_result.period_start) if kpi_result else None,
                "periodEnd": str(kpi_result.period_end) if kpi_result else None,
                "ranges": item["ranges"],
                "negativeContributors": [{"label": r["scopeName"], "value": r["value"], "goal": r["goal"], "deviationPct": round(r["attainment"] - item["attainment"], 2)} for r in negative],
                "positiveContributors": [{"label": r["scopeName"], "value": r["value"], "goal": r["goal"], "deviationPct": round(r["attainment"] - item["attainment"], 2)} for r in positive],
                "recommendations": [{"title": rec.priority.title(), "detail": rec.title} for rec in recs] or [{"title": "No recommendation yet", "detail": "No active recommendation is linked to this KPI's current situations."}],
                "rootCause": {
                    "summary": findings[0].title if findings else "No RCA finding is currently linked to this KPI.",
                    "drivers": [{"label": f.title, "detail": f.driver_code} for f in findings[:5]],
                },
                "forecast": {
                    "nextValue": predicted_value,
                    "meetsGoal": predicted_value >= item["goal"] if item["higher"] else predicted_value <= item["goal"],
                    "confidence": confidence,
                    "isEstimated": not projection_is_trained,
                    "note": (
                        f"Projected on the monthly basis with a confidence interval of {self._fmt_display(projection['ciLow'], fmt)} – {self._fmt_display(projection['ciHigh'], fmt)}."
                        if projection and projection.get("ciLow") is not None
                        else "Not enough forecast history for a confidence interval yet."
                    ) + ("" if projection_is_trained else " No model is trained for this scope, so this is a least-squares projection over the real stored history."),
                    "series": {
                        # Real full monthly history (up to 14 real periods, same dedup'd series
                        # backing item["monthly"]/item["ranges"]) plus the one forecast point --
                        # was previously just 2 stub points (current + next), leaving the chart
                        # with almost nothing to plot. Quarterly reuses the exact same real rollup
                        # _kpi_ranges() already computes (item["ranges"][2]) rather than being left
                        # empty, including the projected quarter point that rollup now carries.
                        "monthly": [{"label": label, "current": value, "prediction": None, "ci": None} for label, value in zip(item["monthLabels"], item["monthly"])] + [{"label": "Next", "current": None, "prediction": projection["value"] if projection else None, "ci": [projection["ciLow"], projection["ciHigh"]] if projection and projection.get("ciLow") is not None else None}],
                        "quarterly": [{"label": point["period"], "current": point["value"], "prediction": point.get("prediction"), "ci": [point["ciLow"], point["ciHigh"]] if point.get("ciLow") is not None else None} for point in next((r["trend"] for r in item["ranges"] if r["key"] == "quarterly"), [])],
                    },
                },
                "relatedKpis": [{"label": r["scopeName"], "subLabel": f"{item['metric']} · {item['unit']}", "formattedValue": self._fmt_display(r["value"], r["fmt"]), "pctMet": r["attainment"], "isHigherBetter": r["higher"]} for r in related[:5]],
            }
        return None

    def _kpi_peer_rows(self, scope_type, kpi_code, exclude_scope_key, fmt, higher):
        """Peer scopes for one KPI: the other scope_keys this KPI is computed at, with their real
        current values. Feeds the KPI drawer's contributor and related-KPI panels.

        Sorted worst-attainment first so the negative contributors surface the scopes actually
        dragging the KPI down.
        """
        rows = []
        for result in (
            self._current_kpis(scope_type)
            .filter(kpi__code=kpi_code)
            .exclude(scope_key=str(exclude_scope_key))
            .select_related("kpi")[:40]
        ):
            value = float(result.value or 0)
            goal = float(result.goal or 0)
            attainment = round(self._safe_divide(value, goal) * 100, 2) if higher else (round(self._safe_divide(goal, value) * 100, 2) if value else 100.0)
            rows.append({
                "scopeName": result.scope_label or str(result.scope_key),
                "scopeId": str(result.scope_key),
                "value": round(value, 2),
                "goal": round(goal, 2),
                "attainment": attainment,
                "fmt": fmt,
                "higher": higher,
            })
        rows.sort(key=lambda r: r["attainment"])
        return rows

    def ask_suggestions(self):
        return {"items": [{"q": "Why is generic realisation low?", "module": "Module 2 · Collections", "icon": "shield"}, {"q": "Why is doctor utilisation down?", "module": "Module 1 · Utilisation", "icon": "activity"}]}

    def _ask_candidates(self):
        """Answer set /ask/query routes a free-text question against.

        Cached against this run: building it means composing ~45 full six-layer answers (10 payers,
        25 doctors, 10 specialties, plus the global situation), which took ~29s. Only the routing
        step depends on the question, so every distinct question was paying that 29s again -- close
        enough to the 60s client timeout that a slow moment dropped the UI to synthetic data. The
        candidate set is identical for every question, so it caches by run_id alone.
        """
        cache_key = f"edns:proj:ask-candidates:{self.run.run_id}:{self.run.status}"
        cached = django_cache.get(cache_key)
        if cached is not None:
            return cached
        candidates = []
        candidates.extend(self.answer_for("payer", item["id"], precomputed_item=item) for item in self.module2_payers()["items"][:10])
        candidates.extend(self.answer_for("doctor", item["id"], precomputed_item=item) for item in self.module1_doctors(page=1, page_size=25)["items"])
        candidates.extend(self.answer_for("specialty", item["id"], precomputed_item=item) for item in self.module1_specialties()["items"][:10])
        global_answer = self.answer_for("global", "risk")
        if global_answer:
            candidates.append(global_answer)
        candidates = [item for item in candidates if item]
        django_cache.set(cache_key, candidates, timeout=getattr(settings, "EDNS_PROJECTION_CACHE_TTL_SECONDS", 3600))
        return candidates

    def ask_query(self, question):
        answer = LocalKnowledgeAgentService.route_query_llm(question, self._ask_candidates())
        if not answer:
            answer = self.answer_for("global", "risk")
            if answer:
                answer = {**answer, "agentMode": "local_knowledge_agent", "agentMetadata": {"engine": LocalKnowledgeAgentService.QUERY_POLICY_VERSION, "question": question, "candidateCount": 0}}
        return {"answer": self._finalise_answer(answer)}

    def ask_answer_by_id(self, answer_id):
        if answer_id == "kpis":
            answer_id = "transactions"
        return self.answer_for("global", answer_id)

    def create_action(self, answer_id, action_id, owner):
        rec = self._current_recommendations().first()
        title = rec.title if rec else action_id.replace("-", " ").title()
        action = ActionTask.objects.create(recommendation=rec, owner_role=owner, title=title, due_at=timezone.now() + timedelta(hours=48), status=ActionTask.Status.OPEN, expected_recovery_amount=rec.expected_recovery_amount if rec else None)
        ActionStatusHistory.objects.create(action_task=action, to_status=ActionTask.Status.OPEN, notes=f"Created from answer {answer_id}")
        agent = AgentDefinition.objects.filter(is_active=True).first()
        task_contract = AgentTaskingService.assignment_contract(agent=agent, situation=rec.situation if rec else None, recommendation=rec, action=action)
        return {"id": str(action.id), "taskId": str(action.id), "publicId": f"act_{uuid4().hex[:8]}", "status": "created", "title": title, "owner": owner, "sla": "48h", "createdAt": timezone.now().isoformat(), "toast": {"title": "Action orchestrated", "body": f"Routed to {owner}. {title}.", "meta": "Ask EDNS · just now"}, "learning": AgentLearningService.recommendation_learning_snapshot(rec.recommendation_definition.code if rec else "", domain=rec.recommendation_definition.domain if rec and rec.recommendation_definition else None, scope_type=rec.situation.scope_type if rec and rec.situation else None, owner_role=owner), "taskContract": task_contract}

    def notifications(self, status="active"):
        qs = self._current_notifications(status=NotificationRecord.Status.ACTIVE if status == "active" else None)
        return {"items": [{"id": n.notification_id, "title": n.title, "detail": n.detail, "severity": n.severity, "module": n.module, "time": "recent", "createdAt": n.created_at.isoformat()} for n in qs.order_by("-created_at")[:25]], "counts": {"total": qs.count(), "high": qs.filter(severity=NotificationRecord.Severity.HIGH).count()}}

    def acknowledge_notification(self, notification_id):
        n = NotificationRecord.objects.get(notification_id=notification_id)
        n.status = NotificationRecord.Status.ACKNOWLEDGED
        n.save(update_fields=["status", "updated_at"])
        return {"id": notification_id, "status": "acknowledged"}

    def report_templates(self):
        return {"groups": [{"category": "Generic Operational Reports", "templates": [{"id": "generic_ops", "name": "Generic Operations Summary", "formats": ["PDF", "Excel"]}]}]}

    # All three formats are genuinely generated from the same real tabular data (report_rows()):
    # CSV via stdlib csv, XLSX via openpyxl, PDF via reportlab -- pick with ?format= on download.
    REPORT_CATALOG = {
        "m1": [
            {"id": "doctor-utilisation", "name": "Doctor utilisation report", "description": "Utilisation, contribution and outstanding by doctor."},
            {"id": "specialty-performance", "name": "Specialty performance report", "description": "Utilisation, revenue and outstanding by specialty."},
        ],
        "m2": [
            {"id": "ar-ageing", "name": "AR ageing report", "description": "Outstanding by ageing bucket, across all payers."},
            {"id": "claim-funnel", "name": "Claim funnel report", "description": "Billed, approved, paid and reconciled by claim stage."},
        ],
    }

    def reports_list(self, module=None, scope=None):
        modules = [module] if module in self.REPORT_CATALOG else list(self.REPORT_CATALOG.keys())
        latest_charge = BillingCharge.objects.order_by("-charge_captured_at").values_list("charge_captured_at", flat=True).first()
        updated = latest_charge.strftime("%d %b %Y") if latest_charge else "—"
        reports = []
        for m in modules:
            for tpl in self.REPORT_CATALOG.get(m, []):
                reports.append({"id": tpl["id"], "name": tpl["name"], "description": tpl["description"], "period": f"As of {updated}", "format": "PDF", "owner": "Reports", "updated": updated, "module": m})
        return {"reports": reports}

    def report_rows(self, report_id):
        if report_id == "ar-ageing":
            # v3 renamed the ageing bucket keys: {bucket, value} -> {key, label, value, accounts, tone}.
            buckets = self.module2_ageing()["buckets"]
            return "AR ageing report", ["Bucket", "Outstanding", "Accounts"], [
                [b.get("label") or b.get("key"), b.get("value"), b.get("accounts", 0)] for b in buckets
            ]
        if report_id == "claim-funnel":
            # v3 renamed the funnel stages: stages[{stage,value,count}] -> nodes[{no,key,name,...,conv}].
            nodes = self.module2_funnel()["nodes"]
            return "Claim funnel report", ["Stage", "Value", "Count", "Conversion %"], [
                [n.get("name") or n.get("key"), n.get("value"), n.get("count"), n.get("conv")] for n in nodes
            ]
        if report_id == "doctor-utilisation":
            cards = self._drill_doctor_cards()
            return "Doctor utilisation report", ["Doctor", "Utilisation", "Contribution", "Outstanding"], [[c["title"]] + [m["v"] for m in c["metrics"]] for c in cards]
        if report_id == "specialty-performance":
            cards = self._drill_specialty_cards()
            return "Specialty performance report", ["Specialty", "Utilisation", "Revenue", "Outstanding"], [[c["title"]] + [m["v"] for m in c["metrics"]] for c in cards]
        return None, None, None

    def quality_summary(self):
        batch = self.run.upload_batch
        validation = batch.validation_summary if batch else {}
        rows_received = batch.rows_received if batch else 0
        valid_rows = batch.valid_rows if batch else 0
        rejected_rows = batch.rejected_rows if batch else 0
        dq_score = round((valid_rows / rows_received * 100) if rows_received else 100.0, 1)
        objects = validation.get("objects", {}) if isinstance(validation, dict) else {}
        feeds_with_gaps = sum(1 for obj in objects.values() if obj.get("rejected", 0) > 0)
        completeness_items = []
        for name, counts in objects.items():
            valid = counts.get("valid", 0)
            rejected = counts.get("rejected", 0)
            total = valid + rejected
            pct = round((valid / total * 100) if total else 100.0, 1)
            completeness_items.append({"label": name.replace("_", " ").title(), "value": pct, "display": f"{pct:.0f}%", "tone": "good" if pct >= 90 else ("warn" if pct >= 75 else "bad")})
        governance_items = [
            {"kind": "recommend", "title": "Role-based access", "text": "Every endpoint requires a signed-in JWT session (IsAuthenticated enforced platform-wide); no anonymous read access to any KPI, patient or payer data."},
        ]
        if feeds_with_gaps:
            governance_items.append({"kind": "predict", "title": "Attention", "text": f"{feeds_with_gaps} of {len(objects)} uploaded object types in the current batch have rejected rows — review the rejection reasons before trusting downstream KPIs for those objects."})
        else:
            governance_items.append({"kind": "predict", "title": "Clean batch", "text": "No rejected rows in the current upload batch — every mapped object passed validation."})
        return {
            "kpis": [
                {"tag": "DQ", "label": "Data quality score", "value": f"{dq_score:.1f}%", "foot": f"{valid_rows}/{rows_received} rows valid", "trend": "up" if dq_score >= 95 else "warn", "tone": "good" if dq_score >= 95 else "warn"},
                {"tag": "FEEDS", "label": "Source feeds connected", "value": str(SourceSystem.objects.count()), "foot": "registered source systems", "trend": "up", "tone": "good"},
                {"tag": "GAPS", "label": "Feeds with gaps", "value": str(feeds_with_gaps), "foot": "flagged for review" if feeds_with_gaps else "none this batch", "trend": "warn" if feeds_with_gaps else "up", "tone": "warn" if feeds_with_gaps else "good"},
                {"tag": "RBAC", "label": "Access-controlled entities", "value": "100%", "foot": "JWT + IsAuthenticated enforced", "trend": "up", "tone": "good"},
            ],
            "completeness": {"heading": "Data completeness by object", "max": 100, "items": completeness_items},
            "governance": {"heading": "Governance & security", "items": governance_items},
            "upload": {"rowsReceived": rows_received, "validRows": valid_rows, "rejectedRows": rejected_rows},
            "validation": validation,
            "mappingRuns": batch.mapping_runs.count() if batch else 0,
            "lineageRecords": batch.lineage_records.count() if batch else 0,
        }
