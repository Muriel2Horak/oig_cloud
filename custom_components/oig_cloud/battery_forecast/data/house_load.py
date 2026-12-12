"""The house's own load: the backup output less a car charging on it.

With ``ev_on_backup_circuit`` the wallbox hangs on the box's backup output, so
the backup load sensors (``actual_aco_p``, ``ac_out_en_day``) count the car.
The battery never feeds it: the car charges only in Home UPS, where the grid
carries the backup output (``ev.backup_guard``). Left in, the car taught the
load profile its charging hours: on box 2206237016 the week of 22.-29. 11. 2026
put 117 kWh of wallbox energy into 346 kWh of backup load, and the profile
expected 1.8 kW at 01:00-04:00 against 0.5-0.8 kW the house drew without it.

Everything that learns or reacts to the house's load subtracts the wallbox here:
the hourly profile history, today's hourly correction and the live load.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ...const import (
    CONF_EV_CHARGER_POWER_ENTITY,
    CONF_EV_ON_BACKUP_CIRCUIT,
    DEFAULT_EV_ON_BACKUP_CIRCUIT,
)

HourlySeries = List[Tuple[datetime, float]]


def backup_ev_power_entity(options: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The wallbox power sensor when the car charges on the backup output."""
    if not options:
        return None
    if not options.get(CONF_EV_ON_BACKUP_CIRCUIT, DEFAULT_EV_ON_BACKUP_CIRCUIT):
        return None
    entity_id = options.get(CONF_EV_CHARGER_POWER_ENTITY)
    return str(entity_id) if entity_id else None


def kw_per_unit(unit: Optional[str]) -> float:
    """kW per unit of a power sensor; the car's sensors report kW unless W."""
    return 0.001 if str(unit or "kW").strip().lower() == "w" else 1.0


def _hour_key(when: datetime) -> Tuple[int, int, int, int]:
    return (when.year, when.month, when.day, when.hour)


def subtract_hourly(load: HourlySeries, ev: Iterable[Tuple[datetime, float]]) -> HourlySeries:
    """Hourly load (kWh) less the car's energy in the same hour, never below 0.

    An hour the car series lacks counts as no charging: a gap in the wallbox
    statistics must not remove house load.
    """
    ev_by_hour: Dict[Tuple[int, int, int, int], float] = {}
    for when, kwh in ev:
        key = _hour_key(when)
        ev_by_hour[key] = ev_by_hour.get(key, 0.0) + max(0.0, float(kwh))
    return [
        (when, max(0.0, float(kwh) - ev_by_hour.get(_hour_key(when), 0.0)))
        for when, kwh in load
    ]


def house_watts(backup_watts: float, car_kw: Optional[float]) -> float:
    """Live backup load (W) less the car's live draw, never below 0."""
    if car_kw is None:
        return backup_watts
    return max(0.0, backup_watts - max(0.0, car_kw) * 1000.0)
