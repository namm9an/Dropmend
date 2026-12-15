"""Pure hand examples. Times are elapsed seconds and money is integer paise."""

from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import Field, NonNegativeInt

from .world import ScenarioInput


class Incident(ScenarioInput):
    id: Literal["BLR-01"]
    source: Literal["synthetic"]
    start_utc: datetime
    zone: Literal["Asia/Kolkata"]
    free_slots: NonNegativeInt
    released_slots: NonNegativeInt
    urgent_deadline_seconds: NonNegativeInt
    own_stops_seconds: NonNegativeInt
    travel_seconds: NonNegativeInt
    handover_seconds: NonNegativeInt
    first_drop_seconds: NonNegativeInt
    partner_quote_paise: NonNegativeInt
    unknown: list[str] = Field(min_length=1)


def lateness(delta: int, *, hard: bool | None) -> int | None:
    """Synthetic soft tariff is INR 1 per started late minute."""
    if hard is not False and delta > 0:
        return None
    return 100 * ((max(0, delta) + 59) // 60)


def whitefield(report: Incident) -> tuple[int, str, int, None]:
    if report.start_utc.utcoffset() != timedelta(0):
        raise ValueError("UTC required")
    start = report.start_utc.astimezone(timezone(timedelta(hours=5, minutes=30)))
    completion = start + timedelta(
        seconds=report.own_stops_seconds
        + report.travel_seconds
        + report.handover_seconds
        + report.first_drop_seconds
    )
    deadline = start + timedelta(seconds=report.urgent_deadline_seconds)
    # Other travel times are missing. This is only the B-first sequence.
    return (
        report.free_slots + report.released_slots,
        completion.strftime("%H:%M"),
        int((completion - deadline).total_seconds()),
        None,
    )


# POLICY-01 costs already include all losses. Probabilities in whole percent.
POLICY = {
    "B": (32000, 72),
    "C": (43000, 86),
    "partner": (60000, 97),
    "split": (48000, 94),
}
# COST-01 components in INR: incentive, fuel, hire, delay, collateral.
EXPENSES = {
    "B": (180, 55, 0, 90, 60),
    "C": (200, 120, 0, 160, 20),
    "partner": (0, 0, 600, 40, 0),
    "split": (250, 100, 0, 20, 30),
}
# Synthetic tie control: B and split have the same reassigned count.
TIES = {"B": (0, 8), "C": (0, 8), "partner": (0, 8), "split": (1, 8)}


def choose(
    floor: int, *, split_confirmed: bool = True, partner_available: bool = True
) -> str | None:
    if not 0 <= floor <= 100:
        raise ValueError("invalid percentage")
    available = {"split": split_confirmed, "partner": partner_available}
    return min(
        (k for k, (_, p) in POLICY.items() if p >= floor and available.get(k, True)),
        key=lambda k: POLICY[k][0],
        default=None,
    )


def costs(extra_loss_paise: int) -> tuple[dict[str, int], str]:
    if extra_loss_paise < 0:
        raise ValueError("negative loss")
    totals = {k: sum(v) * 100 for k, v in EXPENSES.items()}
    totals["B"] += extra_loss_paise
    return totals, min(totals, key=lambda k: (totals[k], *TIES[k], k))


# Arrival and close in local minutes after midnight, value and loss in paise.
INCIDENT = (16 * 60 + 35, 16 * 60, 4200000, 85000)
DISPLAY = {
    "continue": (85000, 91),
    "reorder": (11000, 22),
    "handover": (28000, 8),
    "extend": (0, 35),
}


def warehouse() -> tuple[int, tuple[str, ...], None]:
    """Incident 1048 has a forecast but no comparable expected-cost ledger."""
    arrival, closing, _, _ = INCIDENT
    return (
        arrival - closing,
        ("failure definition", "loss inclusion", "reply delay"),
        None,
    )
