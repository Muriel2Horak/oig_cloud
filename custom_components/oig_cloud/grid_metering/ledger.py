"""Hourly ledger of the OIG grid cost integration.

The grid cost sensors integrate phase power × the current 15-minute price into
day/month/year totals. The ledger keeps the same money per UTC hour, so when
the distributor's reading for an hour arrives the hour can be re-priced:

    distributor cost = distributor kWh × the hour's price weighted by OIG energy
    correction       = distributor cost − OIG cost

The sensors add the corrections of their period to the OIG totals. Hours the
ledger never saw (Home Assistant down, before this feature) get no correction
and stay on OIG. Hours older than the distributor refresh window are folded
into one correction per local day.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta, tzinfo
from typing import Any, Dict, List, Optional, Tuple

from .reconcile import HourMap, floor_hour, local_date, local_midnight_utc

IMPORT = "import"
EXPORT = "export"
FLOWS = (IMPORT, EXPORT)

LEDGER_VERSION = 1
# Day corrections older than this are dropped (covers this and last year).
DAY_CORRECTION_RETENTION = timedelta(days=400)
_ENERGY_EPS_KWH = 1e-6


@dataclass(frozen=True)
class CostDelta:
    """One integration step of the OIG grid cost sensors, all phases summed."""

    import_kwh: float
    import_cost: float
    export_kwh: float
    export_revenue: float
    buy_price: float
    sell_price: float
    hours: float


@dataclass
class HourCost:
    """OIG money and energy of one hour, plus the distributor's kWh once known."""

    import_kwh: float = 0.0
    import_cost: float = 0.0
    export_kwh: float = 0.0
    export_revenue: float = 0.0
    buy_price_hours: float = 0.0
    sell_price_hours: float = 0.0
    hours: float = 0.0
    distributor_import_kwh: Optional[float] = None
    distributor_export_kwh: Optional[float] = None

    def add(self, delta: CostDelta) -> None:
        self.import_kwh += delta.import_kwh
        self.import_cost += delta.import_cost
        self.export_kwh += delta.export_kwh
        self.export_revenue += delta.export_revenue
        self.buy_price_hours += delta.buy_price * delta.hours
        self.sell_price_hours += delta.sell_price * delta.hours
        self.hours += delta.hours

    def _flow(self, flow: str) -> Tuple[float, float, float, Optional[float]]:
        if flow == IMPORT:
            return (
                self.import_kwh,
                self.import_cost,
                self.buy_price_hours,
                self.distributor_import_kwh,
            )
        return (
            self.export_kwh,
            self.export_revenue,
            self.sell_price_hours,
            self.distributor_export_kwh,
        )

    def unit_price(self, flow: str) -> Optional[float]:
        """Price of the hour weighted by OIG energy, else its time-weighted mean."""
        kwh, money, price_hours, _ = self._flow(flow)
        if kwh > _ENERGY_EPS_KWH:
            return money / kwh
        if self.hours > 0:
            return price_hours / self.hours
        return None

    def correction(self, flow: str) -> Optional[float]:
        """Distributor money minus OIG money, or None without a reading or price."""
        _, money, _, distributor_kwh = self._flow(flow)
        price = self.unit_price(flow)
        if distributor_kwh is None or price is None:
            return None
        return distributor_kwh * price - money

    def set_distributor(self, flow: str, kwh: Optional[float]) -> bool:
        attr = "distributor_import_kwh" if flow == IMPORT else "distributor_export_kwh"
        old = getattr(self, attr)
        setattr(self, attr, kwh)
        return old != kwh

    def to_list(self) -> List[Optional[float]]:
        return [
            None if value is None else round(value, 6)
            for value in (getattr(self, f.name) for f in fields(self))
        ]

    @classmethod
    def from_list(cls, values: List[Any]) -> "HourCost":
        names = [f.name for f in fields(cls)]
        return cls(**{name: value for name, value in zip(names, values)})


@dataclass(frozen=True)
class Correction:
    amount: float
    hours: int


class GridCostLedger:
    """OIG grid money per UTC hour and the distributor corrections derived from it."""

    def __init__(self) -> None:
        self._hours: Dict[datetime, HourCost] = {}
        self._day_corrections: Dict[date, List[float]] = {}

    def __len__(self) -> int:
        return len(self._hours)

    def hour(self, hour: datetime) -> Optional[HourCost]:
        return self._hours.get(floor_hour(hour))

    def record(self, when: datetime, delta: CostDelta) -> None:
        """Add an integration step to the hour it was booked in."""
        self._hours.setdefault(floor_hour(when), HourCost()).add(delta)

    def apply_distributor(
        self, flow: str, readings: HourMap, start: datetime, end: datetime
    ) -> int:
        """Store the distributor's kWh for ledger hours in ``[start, end)``.

        Hours the distributor has not delivered are reset to None, so a reading
        withdrawn by the distributor also withdraws its correction. Returns the
        number of hours whose reading changed.
        """
        changed = 0
        for hour, record in self._hours.items():
            if start <= hour < end and record.set_distributor(flow, readings.get(hour)):
                changed += 1
        return changed

    def correction(
        self, flow: str, start: datetime, end: datetime, tz: tzinfo
    ) -> Correction:
        """Sum of corrections of hours (and folded days) in ``[start, end)``."""
        amount = 0.0
        hours = 0
        for hour, record in self._hours.items():
            if not start <= hour < end:
                continue
            value = record.correction(flow)
            if value is not None:
                amount += value
                hours += 1
        index = FLOWS.index(flow)
        for day, values in self._day_corrections.items():
            if start <= local_midnight_utc(day, tz) < end:
                amount += values[index]
        return Correction(amount=round(amount, 4), hours=hours)

    def compact(self, before: datetime, tz: tzinfo) -> int:
        """Fold hours before ``before`` into per-day corrections. Returns hours folded."""
        old = [hour for hour in self._hours if hour < before]
        for hour in old:
            record = self._hours.pop(hour)
            day = self._day_corrections.setdefault(local_date(hour, tz), [0.0, 0.0])
            for index, flow in enumerate(FLOWS):
                day[index] += record.correction(flow) or 0.0
        oldest = (before - DAY_CORRECTION_RETENTION).astimezone(tz).date()
        for day in [d for d in self._day_corrections if d < oldest]:
            del self._day_corrections[day]
        return len(old)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": LEDGER_VERSION,
            "hours": {
                hour.isoformat(): record.to_list()
                for hour, record in sorted(self._hours.items())
            },
            "days": {
                day.isoformat(): [round(v, 4) for v in values]
                for day, values in sorted(self._day_corrections.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Any) -> "GridCostLedger":
        """Restore a saved ledger; anything unreadable starts empty."""
        ledger = cls()
        if not isinstance(data, dict) or data.get("version") != LEDGER_VERSION:
            return ledger
        for key, values in (data.get("hours") or {}).items():
            try:
                ledger._hours[floor_hour(datetime.fromisoformat(key))] = HourCost.from_list(
                    list(values)
                )
            except (TypeError, ValueError):
                continue
        for key, values in (data.get("days") or {}).items():
            try:
                ledger._day_corrections[date.fromisoformat(key)] = [
                    float(values[0]),
                    float(values[1]),
                ]
            except (TypeError, ValueError, IndexError):
                continue
        return ledger
