"""Full battery ahead of weather that ČHMÚ expects to bring the grid down.

Turns the local warnings into the energy the planner has to have in the battery
in each slot. The planner decides when to buy it (see ``PlannerInputs.reserve_kwh``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional

from ..utils_common import parse_timeline_timestamp

CONF_OUTAGE_RESERVE_ENABLED = "outage_reserve_enabled"
CONF_OUTAGE_RESERVE_LEVEL = "outage_reserve_level"
LEVEL_ORANGE = "orange"
LEVEL_YELLOW = "yellow"
_ORANGE_SEVERITY = 3
_MIN_SEVERITY = {LEVEL_ORANGE: _ORANGE_SEVERITY, LEVEL_YELLOW: 2}

# What breaks lines: wind, thunderstorms, ice and heavy snow. Matched by name,
# because ČHMÚ has renumbered its event codes. Heat is left out on purpose: it
# lasts for days and a battery held full through them costs more than it saves.
_LINE_BREAKING_EVENTS = ("vítr", "bouřk", "námraz", "ledovk", "sněž", "sněhov")
# ČHMÚ says itself when a yellow warning concerns the grid; a dusting of snow does not.
_GRID_WORDS = ("energet", "elektř")

# Weather does not keep to the hour of the bulletin.
RESERVE_LEAD = timedelta(hours=2)
# A warning "until further notice" holds only as long as the bulletin is fresh.
_OPEN_ENDED_VALIDITY = timedelta(hours=24)
_SLOT = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class OutageWarning:
    """One local warning the battery should be full for."""

    event: str
    severity: int
    onset: datetime
    ends: datetime

    @property
    def full_from(self) -> datetime:
        return self.onset - RESERVE_LEAD

    def as_dict(self) -> Dict[str, Any]:
        return {
            "event": self.event,
            "severity": self.severity,
            "onset": self.onset.isoformat(),
            "expires": self.ends.isoformat(),
            "full_from": self.full_from.isoformat(),
        }


def _threatens_grid(warning: Mapping[str, Any], min_severity: int) -> bool:
    severity = int(warning.get("severity_level") or 0)
    event = str(warning.get("event") or "").lower()
    if severity < min_severity or not any(e in event for e in _LINE_BREAKING_EVENTS):
        return False
    if severity >= _ORANGE_SEVERITY:
        return True
    description = str(warning.get("description") or "").lower()
    return any(word in description for word in _GRID_WORDS)


def _as_outage_warning(
    warning: Mapping[str, Any], updated: Optional[datetime], now: datetime
) -> Optional[OutageWarning]:
    ends = parse_timeline_timestamp(warning.get("expires"))
    if ends is None and updated is not None:
        ends = updated + _OPEN_ENDED_VALIDITY
    if ends is None or ends <= now:
        return None
    return OutageWarning(
        event=str(warning.get("event")),
        severity=int(warning.get("severity_level") or 0),
        onset=parse_timeline_timestamp(warning.get("onset")) or now,
        ends=ends,
    )


def outage_warnings(
    options: Mapping[str, Any], warning_data: Any, now: datetime
) -> List[OutageWarning]:
    """Warnings the reserve answers, earliest first. Empty when it is turned off."""
    if not options.get(CONF_OUTAGE_RESERVE_ENABLED, False):
        return []
    # Data without a district come from abroad or from a version that took every
    # warning in the country for a local one.
    if not isinstance(warning_data, dict) or not warning_data.get("district"):
        return []
    min_severity = _MIN_SEVERITY.get(
        str(options.get(CONF_OUTAGE_RESERVE_LEVEL)), _ORANGE_SEVERITY
    )
    updated = parse_timeline_timestamp(warning_data.get("last_update"))
    found = [
        _as_outage_warning(warning, updated, now)
        for warning in warning_data.get("local_warnings") or []
        if _threatens_grid(warning, min_severity)
    ]
    return sorted((w for w in found if w), key=lambda w: w.onset)


def reserve_per_slot(
    warnings: List[OutageWarning],
    spot_prices: List[Dict[str, Any]],
    full_kwh: float,
) -> Optional[List[float]]:
    """Energy wanted at the end of each slot, None when no slot wants any."""
    reserve: List[float] = []
    for point in spot_prices:
        start = parse_timeline_timestamp(point.get("time"))
        wanted = start is not None and any(
            w.full_from <= start + _SLOT and start < w.ends for w in warnings
        )
        reserve.append(full_kwh if wanted else 0.0)
    return reserve if any(reserve) else None
