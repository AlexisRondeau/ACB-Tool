"""What depends on the province: the top tax rate used for estimates, and the forms and slips to name."""
from __future__ import annotations

from decimal import Decimal

NAMES = {"QC": "Québec", "ON": "Ontario", "BC": "British Columbia", "AB": "Alberta", "MB": "Manitoba", "SK": "Saskatchewan",
         "NS": "Nova Scotia", "NB": "New Brunswick", "NL": "Newfoundland and Labrador", "PE": "Prince Edward Island",
         "YT": "Yukon", "NT": "Northwest Territories", "NU": "Nunavut"}
RATES_YEAR = 2026
# Top combined (federal + provincial or territorial) rate on ordinary income. PE: 20% + 33% from 2026 (payroll tables show
# 21% from July 2026 only to catch up). Checked in December 2026; review each year after the budgets.
TOP_RATES = {k: Decimal(v) for k, v in {
    "QC": "0.5331", "ON": "0.5353", "BC": "0.535", "AB": "0.48", "MB": "0.504", "SK": "0.475", "NS": "0.54", "NB": "0.525",
    "NL": "0.548", "PE": "0.53", "YT": "0.48", "NT": "0.4705", "NU": "0.445"}.items()}
AUTO = "auto"                           # saved instead of a rate: follow the province


def top_rate(province: str) -> Decimal:
    return TOP_RATES.get(province, TOP_RATES["QC"])


def forms(province: str) -> dict[str, str]:
    """The names of the forms and slips: Québec residents also file a Québec return (TP-1) and get RL slips."""
    if province == "QC":
        return {"schedule": "Federal Schedule 3 · Québec Schedule G (TP-1)", "schedule_short": "Schedule 3 / Schedule G",
                "schedule_long": "Schedule 3 federal / Schedule G Québec", "sheet": "Sales (Sched 3-G)",
                "slips": "T5 / RL-3 / 1042-S", "t4": "T4/RL-1", "carry_back": "form T1A / TP-1012.A",
                "foreign_tax": "federal T2209 and Québec Schedule E"}
    return {"schedule": "Federal Schedule 3", "schedule_short": "Schedule 3", "schedule_long": "Schedule 3",
            "sheet": "Sales (Sched 3)", "slips": "T5 / 1042-S", "t4": "T4", "carry_back": "form T1A",
            "foreign_tax": "federal T2209 and T2036 (provincial credit)"}
