"""Goals for KPIs whose target was previously hard-coded in more than one place.

WHY THIS FILE EXISTS
--------------------
Credit realisation carried FOUR different goals depending on which code path rendered it:

    generic_projection.py:37   card map, hard-coded        95   <- won on the Credit & AR screen
    generic_pipeline.py        CREDIT_REALISATION_PCT      78
    generic_pipeline.py        REVENUE_REALISATION_PCT     78
    generic_pipeline.py        GENERIC_REALISATION_PCT     80
    demo_pipeline.py:1671      contributor block           78

Same measurement, different "Below goal" gap depending on the screen. The card map's 95 also beat
the goal stored against the KPI definition, so changing the definition had no visible effect.

WHY 87
------
Measured, not chosen. Realisation on the MATURED cohort -- claims submitted more than 90 days
before the as-of date, so fully through adjudication, short-pay recovery, appeal and write-off --
was 86.54% (Rs 42.07 Cr collected on Rs 48.61 Cr submitted, Jan-Apr 2026). That is where the metric
actually converges once nothing is left to happen to a claim.

78 was therefore too soft: the hospital already beats it by eight points, so the KPI could never
prompt an action. 95 was unreachable: realisation is capped by leakage (contractual disallowance,
denial, unrecovered short-pay), which is structurally 12-14% of submitted value. 87 sits just above
the measured steady state, which is what a target is for.

Re-derive it after any change to the tariff or claim-lifecycle model:

    SELECT SUM(paid_amount) / SUM(submitted_amount) * 100
    FROM edns_canonical_claim
    WHERE submitted_at < (as_of - INTERVAL 90 DAY);
"""

REALISATION_GOAL_PCT = 87
REALISATION_AMBER_PCT = 82

# Signals stay below the goal deliberately: an alert should fire when realisation is materially
# short, not on every point of ordinary variance around the target.
REALISATION_SIGNAL_THRESHOLD_PCT = 78
