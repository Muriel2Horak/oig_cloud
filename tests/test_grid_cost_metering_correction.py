"""Grid cost sensors with and without distributor readings.

Without a distributor source the totals are exactly the OIG integration. With
one, each integration step is also booked per hour, and the total sensors add
the correction of the hours the distributor has measured.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from custom_components.oig_cloud.entities import computed_sensor as module
from custom_components.oig_cloud.entities.computed_sensor import OigCloudComputedSensor
from custom_components.oig_cloud.grid_metering.ledger import IMPORT, CostDelta
from custom_components.oig_cloud.grid_metering.manager import GridMeteringManager

BOX_ID = "999"
NOW = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)
HOUR = datetime(2026, 12, 11, 8, tzinfo=timezone.utc)


class _State:
    def __init__(self, state: str) -> None:
        self.state = state
        self.last_updated = self.last_changed = NOW
        self.attributes: Dict[str, Any] = {}


class _States:
    def __init__(self, mapping: Dict[str, _State]) -> None:
        self._m = mapping

    def get(self, entity_id: str):
        return self._m.get(entity_id)

    def async_all(self, domain: str = ""):
        return []


class _Store:
    async def async_load(self):
        return None

    async def async_save(self, data):
        return None

    def async_delay_save(self, data_func, delay=0):
        data_func()


def _hass(l1: float, l2: float) -> Any:
    values = {
        "spot_price_current_15min": "4.0",
        "export_price_current_15min": "1.0",
        "actual_aci_wr": str(l1),
        "actual_aci_ws": str(l2),
        "actual_aci_wt": "0",
    }
    return SimpleNamespace(
        states=_States({f"sensor.oig_{BOX_ID}_{k}": _State(v) for k, v in values.items()}),
        async_create_task=lambda coro: coro.close(),
    )


def _sensor(sensor_type: str, manager: Any = None) -> OigCloudComputedSensor:
    for cache in (
        module._energy_stores,
        module._energy_data_cache,
        module._energy_last_update_cache,
        module._energy_cache_loaded,
        module._energy_restore_tasks,
        module._grid_cost_last_update_cache,
    ):
        cache.pop(BOX_ID, None)
    coordinator = SimpleNamespace(
        forced_box_id=BOX_ID,
        hass=None,
        async_add_listener=lambda *a, **k: (lambda: None),
    )
    if manager is not None:
        coordinator.grid_metering = manager
    sensor = OigCloudComputedSensor(coordinator, sensor_type)
    sensor._box_id = BOX_ID
    return sensor


async def _manager(hass) -> GridMeteringManager:
    async def _no_fetch(ids, start, end):
        return {}, {}

    manager = GridMeteringManager(
        hass, BOX_ID, {IMPORT: "cez_pnd:1_consumption"}, store=_Store(), fetch=_no_fetch
    )
    await manager.async_load()
    return manager


def test_step_summary_matches_the_per_phase_accumulators():
    sensor = _sensor("computed_grid_import_cost_l1_today")
    sensor.hass = _hass(l1=2000.0, l2=-1000.0)

    delta = sensor._apply_grid_cost_delta(1800.0)  # 30 min

    assert delta == CostDelta(
        import_kwh=pytest.approx(1.0),
        import_cost=pytest.approx(4.0),
        export_kwh=pytest.approx(0.5),
        export_revenue=pytest.approx(0.5),
        buy_price=4.0,
        sell_price=1.0,
        hours=0.5,
    )
    assert sensor._energy["grid_import_cost_l1_today"] == pytest.approx(4.0)
    assert sensor._energy["grid_export_earn_l2_month"] == pytest.approx(0.5)


def test_step_without_prices_books_nothing():
    sensor = _sensor("computed_grid_import_cost_l1_today")
    sensor.hass = SimpleNamespace(states=_States({}))
    assert sensor._apply_grid_cost_delta(60.0) is None


def test_without_distributor_source_totals_are_unchanged():
    sensor = _sensor("computed_grid_import_cost_month")
    sensor._attr_extra_state_attributes = {}
    assert sensor._with_grid_metering_correction(12.3456) == 12.3456
    assert sensor._with_grid_metering_correction(None) is None
    assert "distributor_correction" not in sensor._attr_extra_state_attributes


async def test_integration_step_is_booked_per_hour(hass):
    manager = await _manager(hass)
    sensor = _sensor("computed_grid_import_cost_month", manager)
    sensor.hass = _hass(l1=1000.0, l2=-500.0)
    module._grid_cost_last_update_cache[BOX_ID] = HOUR

    sensor._integrate_grid_cost(HOUR + timedelta(minutes=30))

    record = manager.ledger.hour(HOUR)
    assert record.import_kwh == pytest.approx(0.5)
    assert record.import_cost == pytest.approx(2.0)
    assert record.export_kwh == pytest.approx(0.25)
    assert record.export_revenue == pytest.approx(0.25)
    assert record.hours == pytest.approx(0.5)


async def test_total_sensor_adds_the_distributor_correction(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Prague")
    freezer.move_to(NOW)
    manager = await _manager(hass)
    manager.record_cost(HOUR, CostDelta(1.0, 4.0, 0.0, 0.0, 4.0, 1.0, 1.0))
    manager.ledger.apply_distributor(IMPORT, {HOUR: 1.25}, HOUR, NOW)

    month = _sensor("computed_grid_import_cost_month", manager)
    month.hass = _hass(l1=0.0, l2=0.0)
    module._energy_cache_loaded[BOX_ID] = True
    module._grid_cost_last_update_cache[BOX_ID] = NOW
    for phase in ("l1", "l2", "l3"):
        month._energy[f"grid_import_cost_{phase}_month"] = 10.0

    value = month._accumulate_grid_cost()

    # OIG 30 CZK; the meter measured 1.25 instead of 1.0 kWh at 4 CZK → +1 CZK.
    assert value == pytest.approx(31.0)
    attrs = month.extra_state_attributes
    assert attrs["oig_value"] == pytest.approx(30.0)
    assert attrs["distributor_correction"] == pytest.approx(1.0)
    assert attrs["distributor_hours"] == 1

    today = _sensor("computed_grid_import_cost_today", manager)
    today.hass = month.hass
    module._energy_cache_loaded[BOX_ID] = True
    module._grid_cost_last_update_cache[BOX_ID] = NOW
    assert today._accumulate_grid_cost() == 0.0  # yesterday's hour is not today

    per_phase = _sensor("computed_grid_import_cost_l1_today", manager)
    per_phase._attr_extra_state_attributes = {}
    assert per_phase._with_grid_metering_correction(5.0) == 5.0  # phases stay OIG

    export = _sensor("computed_grid_export_earnings_month", manager)
    export._attr_extra_state_attributes = {}
    assert export._with_grid_metering_correction(7.0) == 7.0  # no export source
