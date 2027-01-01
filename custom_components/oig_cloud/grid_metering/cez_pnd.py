"""Quarter-hour readings from the cez_pnd integration (ČEZ Distribuce PND).

The recorder only holds the distributor's energy per hour. The cez_pnd fork
(1.1.11-mh.1+) keeps the 15-minute profile in its own store and serves it with
``cez_pnd.get_intervals``. oig_cloud always calls it with ``fetch: false``: it
reads the store only and never makes cez_pnd download from the PND portal, so
the hourly refresh cannot hammer the portal. Without the service (upstream
cez_pnd) nothing is read and the hours stay priced by OIG's own profile.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from homeassistant.core import HomeAssistant

from .ledger import EXPORT, IMPORT, QUARTERS, quarter_of
from .reconcile import floor_hour

DOMAIN = "cez_pnd"
SERVICE_GET_INTERVALS = "get_intervals"
EVENT_INTERVALS_UPDATED = "cez_pnd_intervals_updated"

_STATISTIC = re.compile(r"^cez_pnd:(\d+)_(consumption|production)$")
_STATISTIC_KIND = {IMPORT: "consumption", EXPORT: "production"}
_RESPONSE_FIELD = {IMPORT: "consumption_kwh", EXPORT: "production_kwh"}

# {flow: {UTC hour: [kWh of quarter 0..3]}}, only hours with all four readings.
QuarterSeries = Dict[datetime, List[float]]


def ean_for(statistic_id: str, flow: str) -> Optional[str]:
    """EAN of a cez_pnd energy statistic that matches ``flow``, else None."""
    match = _STATISTIC.match(statistic_id)
    if match is None or match.group(2) != _STATISTIC_KIND[flow]:
        return None
    return match.group(1)


def _quarter_start(value: Any) -> Optional[datetime]:
    try:
        start = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if start.tzinfo is None:
        return None
    start = start.astimezone(timezone.utc)
    if start.minute % 15 or start.second or start.microsecond:
        return None
    return start


def parse_intervals(response: Mapping[str, Any]) -> Dict[str, QuarterSeries]:
    """``get_intervals`` response -> quarter-hours of fully measured hours per flow.

    Unknown readings are ``null`` in the response and an hour missing any of
    its four quarters is left out, so it falls back to the hourly reading.
    """
    slots: Dict[str, Dict[datetime, Dict[int, float]]] = {IMPORT: {}, EXPORT: {}}
    for item in response.get("intervals") or []:
        start = _quarter_start(item.get("start_utc"))
        if start is None:
            continue
        for flow, key in _RESPONSE_FIELD.items():
            value = item.get(key)
            if value is not None:
                hour = slots[flow].setdefault(floor_hour(start), {})
                hour[quarter_of(start)] = max(0.0, float(value))
    return {
        flow: {
            hour: [values[index] for index in range(QUARTERS)]
            for hour, values in hours.items()
            if len(values) == QUARTERS
        }
        for flow, hours in slots.items()
    }


async def async_read_quarters(
    hass: HomeAssistant, ean: str, first: date, last: date
) -> Dict[str, QuarterSeries]:
    """Read the stored quarter-hours of ``[first, last]``; {} without the service."""
    if not hass.services.has_service(DOMAIN, SERVICE_GET_INTERVALS):
        return {}
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_INTERVALS,
        {
            "ean": ean,
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
            "fetch": False,
        },
        blocking=True,
        return_response=True,
    )
    return parse_intervals(response or {})
