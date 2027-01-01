"""Reconcile OIG grid energy with the distributor's meter readings.

Pure functions over hourly series: ``{UTC hour start: kWh}``. The distributor
series (e.g. ČEZ Distribuce PND) arrives hours or days late and only for whole
hours; the OIG series comes from the box's own grid counters. For every hour the
distributor value wins when it exists, otherwise the OIG value is used. The
deviation compares only the hours both sources have.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

HourMap = Mapping[datetime, float]

HOUR = timedelta(hours=1)
# A distributor total below this is too small for a meaningful percentage.
MIN_PERCENT_BASE_KWH = 0.01
# Changes below this are rounding noise, not new distributor data.
_CHANGE_TOLERANCE_KWH = 1e-6


def floor_hour(value: datetime) -> datetime:
    """Start of the UTC hour containing ``value``."""
    return value.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def local_midnight_utc(day: date, tz: tzinfo) -> datetime:
    """UTC instant of local midnight starting ``day``."""
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc)


def local_day_bounds(day: date, tz: tzinfo) -> Tuple[datetime, datetime]:
    """UTC ``[start, end)`` of a local calendar day (23, 24 or 25 hours)."""
    return local_midnight_utc(day, tz), local_midnight_utc(day + timedelta(days=1), tz)


def month_start(day: date) -> date:
    return day.replace(day=1)


def previous_month_start(day: date) -> date:
    return (month_start(day) - timedelta(days=1)).replace(day=1)


def local_date(hour: datetime, tz: tzinfo) -> date:
    return hour.astimezone(tz).date()


@dataclass(frozen=True)
class FlowTotals:
    """Energy of one flow over a period, distributor hours first, OIG for the rest."""

    total_kwh: float
    distributor_kwh: float
    oig_kwh: float
    distributor_hours: int
    oig_hours: int


@dataclass(frozen=True)
class Deviation:
    """OIG against the distributor over the hours both sources measured."""

    oig_kwh: float
    distributor_kwh: float
    hours: int

    @property
    def deviation_kwh(self) -> Optional[float]:
        if self.hours == 0:
            return None
        return round(self.oig_kwh - self.distributor_kwh, 3)

    @property
    def deviation_percent(self) -> Optional[float]:
        """(OIG − distributor) / distributor × 100; positive = OIG measures more."""
        if self.hours == 0 or self.distributor_kwh < MIN_PERCENT_BASE_KWH:
            return None
        return round(
            (self.oig_kwh - self.distributor_kwh) / self.distributor_kwh * 100.0, 2
        )


@dataclass(frozen=True)
class DayDeviation:
    day: date
    deviation: Deviation


@dataclass(frozen=True)
class FlowReport:
    """Everything the sensors show for one flow (import or export)."""

    month: FlowTotals
    month_deviation: Deviation
    previous_month_deviation: Deviation
    last_day: Optional[DayDeviation]
    recent_days: Tuple[DayDeviation, ...]
    last_distributor_hour: Optional[datetime]
    last_oig_hour: Optional[datetime]


def _in_range(hours: HourMap, start: datetime, end: datetime) -> List[datetime]:
    return sorted(h for h in hours if start <= h < end)


def effective_totals(
    oig: HourMap, distributor: HourMap, start: datetime, end: datetime
) -> FlowTotals:
    """Sum ``[start, end)``: the distributor's hour where it exists, else OIG."""
    dist_kwh = oig_kwh = 0.0
    dist_hours = oig_hours = 0
    for hour in sorted(set(_in_range(oig, start, end)) | set(_in_range(distributor, start, end))):
        if hour in distributor:
            dist_kwh += distributor[hour]
            dist_hours += 1
        else:
            oig_kwh += oig[hour]
            oig_hours += 1
    return FlowTotals(
        total_kwh=round(dist_kwh + oig_kwh, 3),
        distributor_kwh=round(dist_kwh, 3),
        oig_kwh=round(oig_kwh, 3),
        distributor_hours=dist_hours,
        oig_hours=oig_hours,
    )


def compare(
    oig: HourMap, distributor: HourMap, start: datetime, end: datetime
) -> Deviation:
    """Deviation over the hours in ``[start, end)`` that both sources have."""
    common = [h for h in _in_range(distributor, start, end) if h in oig]
    return Deviation(
        oig_kwh=round(sum(oig[h] for h in common), 3),
        distributor_kwh=round(sum(distributor[h] for h in common), 3),
        hours=len(common),
    )


def complete_days(
    distributor: HourMap, before: date, tz: tzinfo, limit: int
) -> List[date]:
    """Latest local days before ``before`` that the distributor covers in full."""
    counts = Counter(local_date(h, tz) for h in distributor)
    days: List[date] = []
    for day in sorted(counts, reverse=True):
        if day >= before:
            continue
        start, end = local_day_bounds(day, tz)
        if counts[day] == round((end - start) / HOUR):
            days.append(day)
            if len(days) >= limit:
                break
    return days


def changed_days(previous: HourMap, current: HourMap, tz: tzinfo) -> List[date]:
    """Local days whose distributor hours appeared, vanished or changed value."""
    days = set()
    for hour in set(previous) | set(current):
        old = previous.get(hour)
        new = current.get(hour)
        if old is None or new is None or abs(old - new) > _CHANGE_TOLERANCE_KWH:
            days.add(local_date(hour, tz))
    return sorted(days)


def with_quarter_sums(
    hourly: HourMap, quarters: Mapping[datetime, Sequence[float]]
) -> Dict[datetime, float]:
    """Hourly readings, with every fully measured quarter-hour set summed in.

    The quarter-hours win: they cover hours the hourly statistic missed (the
    distributor's store fills gaps across downloads) and agree with it elsewhere.
    """
    merged = dict(hourly)
    for hour, values in quarters.items():
        merged[hour] = round(sum(values), 6)
    return merged


def build_flow_report(
    oig: HourMap,
    distributor: HourMap,
    now: datetime,
    tz: tzinfo,
    recent_days: int = 7,
) -> FlowReport:
    """Month-to-date totals and the deviations for one flow."""
    today = now.astimezone(tz).date()
    month_begin = local_midnight_utc(month_start(today), tz)
    prev_begin = local_midnight_utc(previous_month_start(today), tz)
    days = [
        DayDeviation(day, compare(oig, distributor, *local_day_bounds(day, tz)))
        for day in complete_days(distributor, today, tz, recent_days)
    ]
    return FlowReport(
        month=effective_totals(oig, distributor, month_begin, now),
        month_deviation=compare(oig, distributor, month_begin, now),
        previous_month_deviation=compare(oig, distributor, prev_begin, month_begin),
        last_day=days[0] if days else None,
        recent_days=tuple(days),
        last_distributor_hour=max(distributor) if distributor else None,
        last_oig_hour=max(oig) if oig else None,
    )
