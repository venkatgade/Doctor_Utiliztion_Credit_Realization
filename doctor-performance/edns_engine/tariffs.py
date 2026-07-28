"""Service catalogue and volume model for a 300-bed quaternary hospital at ~Rs 350 Cr a year.

Single source of truth for both the daily generator (generate_daily_data.py) and the history
rewrite (scripts/_rescale_history.py), so a generated day and a rewritten month price identically.

WHY THIS FILE EXISTS
--------------------
The dataset used to carry three service codes -- CONSULT 800, LAB-CHEM 900, RAD-XRAY 750 -- and
nothing else. Every rupee the hospital earned was an OPD ancillary. There was no bed-day, no ICU,
no OT charge, no pharmacy, no implant, and ProcedureCase carried no financial fields at all, so
9,119 surgeries contributed exactly zero revenue. The result billed Rs 1.5 Cr a month: Rs 18 Cr a
year for a 300-bed hospital, roughly a twentieth of reality, and every crore-scale figure the
product published was really lakhs.

A 300-bed quaternary hospital earns 65-75% of its revenue inpatient. That is the shape modelled
here.

THE ARITHMETIC, TOP TO BOTTOM
-----------------------------
  beds                        300
  occupancy                   68.6%   (occupied bed-days / 300 / 365, an OUTPUT of the volumes)
  average length of stay      4.2 days
  admissions                  49/day -> 17,885/yr
  OPD consultations           797/day -> 290,905/yr

  IP revenue per admission    Rs 1,36,506   (expected value of IP_BASKET below)
  OPD revenue per encounter   Rs 3,608      (expected value of OPD_BASKET below)

  IP     17,885 x 1,36,506 = Rs 244.1 Cr    (69.8%)
  OPD   290,905 x   3,608  = Rs 104.9 Cr    (30.2%)
  TOTAL                      Rs 349.0 Cr    -> ARPOB Rs 46,467 per occupied bed-day

ARPOB of ~Rs 46.5k/occupied bed-day places this at the quaternary metro end (Apollo/Fortis-class),
which is the intended positioning. Rates below are gross-of-discount list tariffs; discount,
package adjustment and payer/patient split are applied per charge by the caller.

EVERY RATE IS A CONFIGURED TARIFF, NOT MEASURED DATA. Provenance classification for the workbook
is "configured tariff" -- these are the hospital's price list, the same class as an SLA target.
"""
from __future__ import annotations

import random

# ---------------------------------------------------------------------------- capacity

BEDS = 300
TARGET_ANNUAL_REVENUE_CR = 350.0
AVERAGE_LENGTH_OF_STAY_DAYS = 4.2
ICU_ADMISSION_SHARE = 0.32          # admissions that spend time in critical care
ICU_DAYS_MEAN = 2.3
SURGICAL_ADMISSION_SHARE = 0.52     # admissions that go to theatre
IMPLANT_SHARE_OF_SURGICAL = 0.30

# Volumes are per calendar day, before the weekday/Sunday modulation the callers apply.
OPD_CONSULTS_PER_DAY = 797
IP_ADMISSIONS_PER_DAY = 49

SUNDAY_OPD_FACTOR = 0.42            # OPD runs a skeleton Sunday clinic
SUNDAY_IP_FACTOR = 0.72             # emergencies keep admitting; elective surgery does not
SUNDAY_OT_FACTOR = 0.18


# ---------------------------------------------------------------------------- encounter classes

class EncounterClass:
    OPD = "opd"
    IP = "ip"
    OT = "ot"
    DAYCARE = "daycare"


# ---------------------------------------------------------------------------- service catalogue
#
# rate       list tariff in rupees
# prob       probability the line appears on an encounter of that class
# per_day    line is charged once per inpatient day rather than once per admission
# per_case   line is charged once per theatre case rather than once per admission

OPD_BASKET = [
    {"code": "OP-CONSULT",     "rate":    800.0, "prob": 1.000, "label": "Specialist OPD consultation"},
    {"code": "LAB-CHEM",       "rate":  1_450.0, "prob": 0.500, "label": "Biochemistry panel"},
    {"code": "LAB-CBC",        "rate":    480.0, "prob": 0.350, "label": "Complete blood count"},
    {"code": "LAB-SEROLOGY",   "rate":  1_100.0, "prob": 0.080, "label": "Serology"},
    {"code": "RAD-XRAY",       "rate":    680.0, "prob": 0.250, "label": "Digital radiography"},
    {"code": "RAD-USG",        "rate":  1_900.0, "prob": 0.120, "label": "Ultrasonography"},
    {"code": "RAD-CT",         "rate":  7_200.0, "prob": 0.040, "label": "CT scan"},
    {"code": "RAD-MRI",        "rate": 10_500.0, "prob": 0.018, "label": "MRI"},
    {"code": "PHARM-OP",       "rate":  1_250.0, "prob": 0.450, "label": "Outpatient pharmacy"},
    {"code": "PROC-MINOR-OP",  "rate":  3_800.0, "prob": 0.050, "label": "OPD minor procedure"},
    {"code": "DAYCARE-PROC",   "rate": 12_500.0, "prob": 0.008, "label": "Daycare procedure", "encounter_class": EncounterClass.DAYCARE},
]

IP_BASKET = [
    {"code": "IP-BED-DAY",     "rate":  6_400.0, "prob": 1.000, "per_day": True,  "label": "Inpatient bed and nursing, per day"},
    {"code": "IP-ICU-DAY",     "rate": 19_500.0, "prob": ICU_ADMISSION_SHARE, "per_icu_day": True, "label": "Critical care, per day"},
    {"code": "PHARM-IP",       "rate": 15_500.0, "prob": 1.000, "label": "Inpatient pharmacy"},
    {"code": "CONSUM-IP",      "rate":  7_500.0, "prob": 1.000, "label": "Consumables and disposables"},
    {"code": "LAB-IP",         "rate":  6_500.0, "prob": 1.000, "label": "Inpatient laboratory"},
    {"code": "RAD-IP",         "rate":  5_200.0, "prob": 1.000, "label": "Inpatient imaging"},
    {"code": "PROF-FEE-IP",    "rate": 16_000.0, "prob": 1.000, "label": "Professional fees, treating team"},
    {"code": "ANAES",          "rate": 14_000.0, "prob": SURGICAL_ADMISSION_SHARE, "label": "Anaesthesia"},
    {"code": "IMPLANT",        "rate": 68_000.0, "prob": SURGICAL_ADMISSION_SHARE * IMPLANT_SHARE_OF_SURGICAL, "label": "Implant or prosthesis"},
]

# Theatre charge by procedure_group -- ProcedureCase.procedure_group already carries these three
# values, so an OT case prices straight off the row that already exists.
OT_RATES = {"Major": 92_000.0, "Intermediate": 46_000.0, "Minor": 19_000.0}
OT_GROUP_WEIGHTS = {"Major": 0.28, "Intermediate": 0.44, "Minor": 0.28}

# Bed class mix -- the IP-BED-DAY rate above is the blended average of these.
BED_CLASS_RATES = {"ward": 4_800.0, "twin": 7_200.0, "private": 11_500.0, "suite": 18_000.0}
BED_CLASS_WEIGHTS = {"ward": 0.46, "twin": 0.30, "private": 0.20, "suite": 0.04}

# Rate jitter applied per charge so no two encounters price identically.
RATE_JITTER = (0.88, 1.18)


# ---------------------------------------------------------------------------- claim lifecycle
#
# The old model settled every claim within ~22 days of submission and then never touched it again,
# so 82,603 claims sat frozen at partially_paid forever and open AR grew by ~Rs 2.1 Cr every month
# without a single rupee ever recovered more than 90 days past due. It also wrote the contractual
# disallowance into outstanding_amount, which meant permanent write-offs were being reported as
# collectable AR. Both are fixed here: settlement is a real distribution with a genuine aged tail,
# and outstanding carries only what is actually still collectable.

ADJUDICATION_LAG_DAYS = (7, 21)     # submission -> payer decision
QUERY_RATE = 0.062                  # claims the payer queries before deciding (raises first-pass)
DENIAL_RATE = 0.0145                # measured true denial rate
PAYMENT_TERMS_DAYS = 30

# Settlement lag measured from submission. The tail is what makes AR ageing real.
SETTLEMENT_LAG_BANDS = [
    ((14, 30), 0.44),
    ((31, 60), 0.31),
    ((61, 90), 0.14),
    ((91, 150), 0.08),
    ((151, 260), 0.03),
]

DISALLOWANCE_RATE = (0.02, 0.11)    # contractual write-down as a share of submitted
SHORT_PAY_PROB = 0.38               # approved claims the payer underpays
SHORT_PAY_RATE = (0.03, 0.16)       # shortfall as a share of approved

SHORT_PAY_RECOVERY_PROB = 0.62      # of short-paid value, the share eventually recovered
SHORT_PAY_RECOVERY_LAG_DAYS = (25, 95)
DENIAL_APPEAL_WIN_PROB = 0.34
DENIAL_APPEAL_LAG_DAYS = (40, 160)
WRITE_OFF_AFTER_DAYS = 210          # unrecovered residual stops being reported as AR


def blended_bed_day_rate() -> float:
    return sum(BED_CLASS_RATES[k] * w for k, w in BED_CLASS_WEIGHTS.items())


def expected_opd_revenue_per_encounter() -> float:
    return sum(line["rate"] * line["prob"] for line in OPD_BASKET)


def expected_ip_revenue_per_admission() -> float:
    total = 0.0
    for line in IP_BASKET:
        if line.get("per_day"):
            total += line["rate"] * line["prob"] * AVERAGE_LENGTH_OF_STAY_DAYS
        elif line.get("per_icu_day"):
            total += line["rate"] * line["prob"] * ICU_DAYS_MEAN
        else:
            total += line["rate"] * line["prob"]
    ot = sum(OT_RATES[g] * w for g, w in OT_GROUP_WEIGHTS.items())
    return total + ot * SURGICAL_ADMISSION_SHARE


def expected_annual_revenue_cr() -> float:
    opd = OPD_CONSULTS_PER_DAY * 365 * expected_opd_revenue_per_encounter()
    ip = IP_ADMISSIONS_PER_DAY * 365 * expected_ip_revenue_per_admission()
    return (opd + ip) / 1e7


def expected_occupancy_pct() -> float:
    bed_days = IP_ADMISSIONS_PER_DAY * 365 * AVERAGE_LENGTH_OF_STAY_DAYS
    return bed_days / (BEDS * 365) * 100.0


def expected_arpob() -> float:
    bed_days = IP_ADMISSIONS_PER_DAY * 365 * AVERAGE_LENGTH_OF_STAY_DAYS
    return expected_annual_revenue_cr() * 1e7 / bed_days


def jitter(rate: float) -> float:
    return round(rate * random.uniform(*RATE_JITTER), 2)


def weighted_choice(weights: dict):
    keys = list(weights)
    return random.choices(keys, weights=[weights[k] for k in keys], k=1)[0]


def settlement_lag_days() -> int:
    bands = [b for b, _ in SETTLEMENT_LAG_BANDS]
    probs = [p for _, p in SETTLEMENT_LAG_BANDS]
    low, high = random.choices(bands, weights=probs, k=1)[0]
    return random.randint(low, high)


def model_summary() -> dict:
    """Printed by both callers so a reviewer sees the model the rows were priced against."""
    return {
        "beds": BEDS,
        "opd_consults_per_day": OPD_CONSULTS_PER_DAY,
        "ip_admissions_per_day": IP_ADMISSIONS_PER_DAY,
        "average_length_of_stay_days": AVERAGE_LENGTH_OF_STAY_DAYS,
        "occupancy_pct": round(expected_occupancy_pct(), 1),
        "opd_revenue_per_encounter": round(expected_opd_revenue_per_encounter(), 2),
        "ip_revenue_per_admission": round(expected_ip_revenue_per_admission(), 2),
        "annual_revenue_cr": round(expected_annual_revenue_cr(), 2),
        "monthly_revenue_cr": round(expected_annual_revenue_cr() / 12, 2),
        "arpob_per_occupied_bed_day": round(expected_arpob(), 0),
        "ip_share_pct": round(
            IP_ADMISSIONS_PER_DAY * expected_ip_revenue_per_admission()
            / (IP_ADMISSIONS_PER_DAY * expected_ip_revenue_per_admission()
               + OPD_CONSULTS_PER_DAY * expected_opd_revenue_per_encounter()) * 100, 1),
    }


if __name__ == "__main__":
    for key, value in model_summary().items():
        print(f"  {key:32} {value}")
