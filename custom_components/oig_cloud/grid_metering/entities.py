"""Sensors for grid energy checked against the distributor's meter."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional

from homeassistant.core import callback

from ..entities.base_sensor import OigCloudSensor
from ..sensors.SENSOR_TYPES_GRID_METERING import SENSOR_TYPES_GRID_METERING
from .manager import FlowView, GridMeteringManager, configured_sources
from .reconcile import DayDeviation, Deviation, local_midnight_utc, month_start


def expected_sensor_types(options: Mapping[str, Any]) -> set[str]:
    """Sensor types to keep for these options: those whose flow has a source."""
    flows = set(configured_sources(options))
    return {
        sensor_type
        for sensor_type, config in SENSOR_TYPES_GRID_METERING.items()
        if config["metering_flow"] in flows
    }


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _deviation_attrs(deviation: Deviation) -> Dict[str, Any]:
    return {
        "oig_kwh": deviation.oig_kwh,
        "distributor_kwh": deviation.distributor_kwh,
        "deviation_kwh": deviation.deviation_kwh,
        "deviation_percent": deviation.deviation_percent,
        "hours_compared": deviation.hours,
    }


def _day_row(item: DayDeviation) -> Dict[str, Any]:
    return {"date": item.day.isoformat(), **_deviation_attrs(item.deviation)}


class OigGridMeteringSensor(OigCloudSensor):
    """One figure of the distributor/OIG reconciliation for one flow."""

    def __init__(
        self, coordinator: Any, sensor_type: str, manager: GridMeteringManager
    ) -> None:
        super().__init__(coordinator, sensor_type)
        config = SENSOR_TYPES_GRID_METERING[sensor_type]
        self._manager = manager
        self._flow: str = config["metering_flow"]
        self._metric: str = config["metering_metric"]
        self._remove_listener: Optional[Callable[[], None]] = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._remove_listener = self._manager.async_add_listener(
            self._handle_metering_update
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        await super().async_will_remove_from_hass()

    @callback
    def _handle_metering_update(self) -> None:
        if getattr(self, "hass", None) is not None:
            self.async_write_ha_state()

    def _view(self) -> Optional[FlowView]:
        snapshot = self._manager.snapshot
        if snapshot is None:
            return None
        return snapshot.flows.get(self._flow)

    @property
    def available(self) -> bool:
        view = self._view()
        return view is not None and view.report is not None

    def _deviation(self, view: FlowView) -> Optional[Deviation]:
        report = view.report
        if report is None:
            return None
        if self._metric.startswith("day_"):
            return report.last_day.deviation if report.last_day else None
        return report.month_deviation

    @property
    def native_value(self) -> Optional[float]:
        view = self._view()
        if view is None or view.report is None:
            return None
        if self._metric == "month_energy":
            return view.report.month.total_kwh
        deviation = self._deviation(view)
        if deviation is None:
            return None
        if self._metric.endswith("_percent"):
            return deviation.deviation_percent
        return deviation.deviation_kwh

    @property
    def last_reset(self) -> Optional[datetime]:
        """Month-to-date energy restarts at local midnight on the 1st."""
        if self._metric != "month_energy":
            return None
        tz = self._manager.tz
        snapshot = self._manager.snapshot
        if snapshot is None:
            return None
        today = snapshot.computed_at.astimezone(tz).date()
        return local_midnight_utc(month_start(today), tz).astimezone(tz)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        snapshot = self._manager.snapshot
        view = self._view()
        if snapshot is None or view is None:
            return {}
        attrs: Dict[str, Any] = {
            "source_statistic": view.statistic_id,
            "source_status": view.status,
            "oig_statistic": view.oig_statistic_id,
            "computed_at": _iso(snapshot.computed_at),
            "recalculated_days": [day.isoformat() for day in view.recalculated_days],
            "recalculated_at": _iso(view.recalculated_at),
        }
        report = view.report
        if report is None:
            return attrs
        attrs["last_distributor_hour"] = _iso(report.last_distributor_hour)
        attrs["last_oig_hour"] = _iso(report.last_oig_hour)
        if self._metric == "month_energy":
            attrs.update(
                {
                    "distributor_kwh": report.month.distributor_kwh,
                    "oig_kwh": report.month.oig_kwh,
                    "distributor_hours": report.month.distributor_hours,
                    "distributor_quarter_hours": view.quarter_hours,
                    "oig_hours": report.month.oig_hours,
                }
            )
        elif self._metric.startswith("day_"):
            attrs.update(self._day_attrs(report.last_day, report.recent_days))
        else:
            attrs.update(_deviation_attrs(report.month_deviation))
            attrs.update(
                {
                    f"previous_month_{key}": value
                    for key, value in _deviation_attrs(
                        report.previous_month_deviation
                    ).items()
                }
            )
        return attrs

    @staticmethod
    def _day_attrs(
        last_day: Optional[DayDeviation], recent: tuple[DayDeviation, ...]
    ) -> Dict[str, Any]:
        attrs: Dict[str, Any] = {"date": None}
        if last_day is not None:
            attrs = {"date": last_day.day.isoformat(), **_deviation_attrs(last_day.deviation)}
        attrs["recent_days"] = [_day_row(item) for item in recent]
        return attrs


def create_sensors(
    coordinator: Any, manager: GridMeteringManager
) -> List[OigGridMeteringSensor]:
    """Sensors for every flow that has a distributor source."""
    return [
        OigGridMeteringSensor(coordinator, sensor_type, manager)
        for sensor_type, config in SENSOR_TYPES_GRID_METERING.items()
        if config["metering_flow"] in manager.sources
    ]


__all__ = [
    "OigGridMeteringSensor",
    "create_sensors",
    "expected_sensor_types",
]
