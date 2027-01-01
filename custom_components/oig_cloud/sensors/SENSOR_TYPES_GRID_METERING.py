"""Sensor types for grid energy checked against the distributor's meter.

Created only when a distributor statistic is configured for the flow
(``grid_meter_import_statistic`` / ``grid_meter_export_statistic``, e.g. the
cez_pnd integration's ``cez_pnd:<EAN>_consumption``). Without one, nothing here
exists and the integration behaves exactly as before.

``metering_flow`` / ``metering_metric`` tell OigGridMeteringSensor what to show.
Deviation = OIG − distributor over the hours both measured; positive means the
box measured more than the meter.
"""

from typing import Any, Dict

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfEnergy

_KWH = UnitOfEnergy.KILO_WATT_HOUR


def _month_energy(flow: str, name: str, name_cs: str, icon: str) -> Dict[str, Any]:
    return {
        "name": name,
        "name_cs": name_cs,
        "device_class": SensorDeviceClass.ENERGY,
        "unit_of_measurement": _KWH,
        "state_class": SensorStateClass.TOTAL,
        "icon": icon,
        "node_id": None,
        "node_key": None,
        "sensor_type_category": "grid_metering",
        "device_mapping": "analytics",
        "metering_flow": flow,
        "metering_metric": "month_energy",
    }


def _deviation(
    flow: str, metric: str, name: str, name_cs: str, unit: str
) -> Dict[str, Any]:
    return {
        "name": name,
        "name_cs": name_cs,
        "unit_of_measurement": unit,
        "state_class": SensorStateClass.MEASUREMENT,
        "icon": "mdi:scale-unbalanced",
        "node_id": None,
        "node_key": None,
        "sensor_type_category": "grid_metering",
        "device_mapping": "analytics",
        "metering_flow": flow,
        "metering_metric": metric,
    }


SENSOR_TYPES_GRID_METERING: Dict[str, Dict[str, Any]] = {
    "grid_metered_import_month": _month_energy(
        "import",
        "Grid Import This Month (metered)",
        "Odběr ze sítě tento měsíc (podle elektroměru)",
        "mdi:transmission-tower-import",
    ),
    "grid_metered_export_month": _month_energy(
        "export",
        "Grid Export This Month (metered)",
        "Dodávka do sítě tento měsíc (podle elektroměru)",
        "mdi:transmission-tower-export",
    ),
    "grid_import_deviation_day": _deviation(
        "import",
        "day_kwh",
        "Grid Import Deviation OIG vs Meter (day)",
        "Odchylka odběru OIG od elektroměru (den)",
        _KWH,
    ),
    "grid_import_deviation_day_percent": _deviation(
        "import",
        "day_percent",
        "Grid Import Deviation OIG vs Meter (day, %)",
        "Odchylka odběru OIG od elektroměru (den, %)",
        PERCENTAGE,
    ),
    "grid_import_deviation_month": _deviation(
        "import",
        "month_kwh",
        "Grid Import Deviation OIG vs Meter (month)",
        "Odchylka odběru OIG od elektroměru (měsíc)",
        _KWH,
    ),
    "grid_import_deviation_month_percent": _deviation(
        "import",
        "month_percent",
        "Grid Import Deviation OIG vs Meter (month, %)",
        "Odchylka odběru OIG od elektroměru (měsíc, %)",
        PERCENTAGE,
    ),
    "grid_export_deviation_day": _deviation(
        "export",
        "day_kwh",
        "Grid Export Deviation OIG vs Meter (day)",
        "Odchylka dodávky OIG od elektroměru (den)",
        _KWH,
    ),
    "grid_export_deviation_day_percent": _deviation(
        "export",
        "day_percent",
        "Grid Export Deviation OIG vs Meter (day, %)",
        "Odchylka dodávky OIG od elektroměru (den, %)",
        PERCENTAGE,
    ),
    "grid_export_deviation_month": _deviation(
        "export",
        "month_kwh",
        "Grid Export Deviation OIG vs Meter (month)",
        "Odchylka dodávky OIG od elektroměru (měsíc)",
        _KWH,
    ),
    "grid_export_deviation_month_percent": _deviation(
        "export",
        "month_percent",
        "Grid Export Deviation OIG vs Meter (month, %)",
        "Odchylka dodávky OIG od elektroměru (měsíc, %)",
        PERCENTAGE,
    ),
}

__all__ = ["SENSOR_TYPES_GRID_METERING"]
