"""What the car's battery and cable look like when the car's own cloud is silent.

On 7. 12. 2026 the car integration lost its login in the evening; with no SoC
the planner planned nothing and the car, plugged in for a 6:00 departure, was
not charged. The wallbox still knew the car was there: its OCPP connector
status says whether a car is plugged in and whether it stopped drawing, and
its meter counts the energy that went in. An AC wallbox never learns the SoC
itself (IEC 61851 carries no SoC), so the SoC is carried on from the last
value the car reported, or assumed empty when nothing is known: the car stops
by itself when full, and charging in the cheapest slots costs least.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

# OCPP 1.6 ChargePointStatus values with a car on the cable.
_CONNECTOR_CAR_PRESENT = {"preparing", "charging", "suspendedev", "suspendedevse", "finishing"}
_CONNECTOR_NO_CAR = {"available"}
# The car stopped drawing while the wallbox allows it: full, or at its limit.
CONNECTOR_CAR_FULL = "suspendedev"

SOC_FROM_CAR = "car"
SOC_ESTIMATED = "estimated"
SOC_CAR_FULL = "full"
SOC_ASSUMED_EMPTY = "assumed_empty"


def connector_plugged(raw: Optional[str]) -> Optional[bool]:
    """True/False from the connector status, None when it says nothing."""
    value = (raw or "").strip().lower()
    if value in _CONNECTOR_CAR_PRESENT:
        return True
    if value in _CONNECTOR_NO_CAR:
        return False
    return None


def connector_says_full(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() == CONNECTOR_CAR_FULL


@dataclass(frozen=True)
class SocMemory:
    """The last SoC the car reported while it sat on the cable."""

    pct: float
    at: datetime
    energy_kwh: Optional[float]

    def as_dict(self) -> dict[str, Any]:
        return {"pct": self.pct, "at": self.at.isoformat(), "energy_kwh": self.energy_kwh}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["SocMemory"]:
        if not isinstance(raw, Mapping):
            return None
        try:
            pct = float(raw["pct"])
            at = datetime.fromisoformat(str(raw["at"]))
        except (KeyError, TypeError, ValueError):
            return None
        energy = raw.get("energy_kwh")
        try:
            energy_kwh = None if energy is None else float(energy)
        except (TypeError, ValueError):
            energy_kwh = None
        return cls(pct=pct, at=at, energy_kwh=energy_kwh)


def carried_soc(
    memory: Optional[SocMemory],
    *,
    energy_now_kwh: Optional[float],
    capacity_kwh: float,
    limit_pct: float,
) -> Optional[float]:
    """The remembered SoC plus what the wallbox metered since, capped at the limit."""
    if memory is None or capacity_kwh <= 0:
        return None
    added = 0.0
    if memory.energy_kwh is not None and energy_now_kwh is not None:
        added = max(0.0, energy_now_kwh - memory.energy_kwh) / capacity_kwh * 100.0
    return min(float(limit_pct), memory.pct + added)


def fallback_soc(
    memory: Optional[SocMemory],
    *,
    connector_raw: Optional[str],
    energy_now_kwh: Optional[float],
    capacity_kwh: float,
    limit_pct: float,
) -> tuple[float, str]:
    """A SoC to plan with while the car reports none; the car must be plugged in."""
    if connector_says_full(connector_raw):
        return float(limit_pct), SOC_CAR_FULL
    carried = carried_soc(
        memory, energy_now_kwh=energy_now_kwh, capacity_kwh=capacity_kwh, limit_pct=limit_pct
    )
    if carried is not None:
        return carried, SOC_ESTIMATED
    return 0.0, SOC_ASSUMED_EMPTY
