"""The car while its own cloud is silent: the wallbox's view (7. 12. 2026)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.oig_cloud.ev.car_state import (
    SOC_ASSUMED_EMPTY,
    SOC_CAR_FULL,
    SOC_ESTIMATED,
    SOC_FROM_CAR,
    SocMemory,
    carried_soc,
    connector_plugged,
    fallback_soc,
)
from custom_components.oig_cloud.ev.runtime import EvRuntime

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 12, 7, 22, 0, tzinfo=TZ)

OPTIONS = {
    "ev_soc_entity": "sensor.car_soc",
    "ev_plugged_entity": "binary_sensor.car_plugged",
    "ev_connector_status_entity": "sensor.wallbox_connector",
    "ev_charger_energy_entity": "sensor.wallbox_energy",
    "ev_capacity_kwh": 25.0,
    "ev_charge_limit_pct": 100,
}


class _States:
    def __init__(self, values):
        self.values = values

    def get(self, entity_id):
        value = self.values.get(entity_id)
        return None if value is None else SimpleNamespace(state=value, attributes={})


def _runtime(states, options=OPTIONS):
    hass = SimpleNamespace(states=_States(states), data={})
    return EvRuntime(hass, "entry", options), hass.states


@pytest.mark.parametrize(
    ("raw", "plugged"),
    [("Preparing", True), ("Charging", True), ("SuspendedEV", True), ("Available", False),
     ("unavailable", None), (None, None)],
)
def test_connector_status_tells_whether_a_car_is_on_the_cable(raw, plugged):
    assert connector_plugged(raw) is plugged


def test_carried_soc_adds_metered_energy_and_stops_at_the_limit():
    memory = SocMemory(pct=40.0, at=NOW, energy_kwh=100.0)

    assert carried_soc(memory, energy_now_kwh=105.0, capacity_kwh=25.0, limit_pct=100) == 60.0
    assert carried_soc(memory, energy_now_kwh=130.0, capacity_kwh=25.0, limit_pct=80) == 80.0
    assert carried_soc(memory, energy_now_kwh=None, capacity_kwh=25.0, limit_pct=100) == 40.0
    assert carried_soc(None, energy_now_kwh=105.0, capacity_kwh=25.0, limit_pct=100) is None


def test_fallback_prefers_a_full_car_then_memory_then_empty():
    memory = SocMemory(pct=40.0, at=NOW, energy_kwh=None)
    kwargs = {"energy_now_kwh": None, "capacity_kwh": 25.0, "limit_pct": 90}

    assert fallback_soc(memory, connector_raw="SuspendedEV", **kwargs) == (90.0, SOC_CAR_FULL)
    assert fallback_soc(memory, connector_raw="Preparing", **kwargs) == (40.0, SOC_ESTIMATED)
    assert fallback_soc(None, connector_raw="Preparing", **kwargs) == (0.0, SOC_ASSUMED_EMPTY)


def test_memory_survives_a_round_trip_and_rejects_garbage():
    memory = SocMemory(pct=40.0, at=NOW, energy_kwh=12.5)

    assert SocMemory.from_dict(memory.as_dict()) == memory
    assert SocMemory.from_dict({"pct": "x", "at": "now"}) is None
    assert SocMemory.from_dict(None) is None


def test_a_plugged_car_without_soc_is_still_planned_for():
    """7. 12. 2026: the car's cloud lost its login; the car got no charge."""
    runtime, _ = _runtime(
        {"sensor.car_soc": "unavailable", "binary_sensor.car_plugged": "unavailable",
         "sensor.wallbox_connector": "Preparing"}
    )

    request = runtime.build_request(NOW)

    assert request is not None
    assert request.plugged_in is True
    assert request.soc_pct == 0.0
    assert runtime.soc_source == SOC_ASSUMED_EMPTY
    assert runtime.last_request_issue is None


def test_the_last_soc_on_the_cable_is_carried_on_with_the_wallbox_meter():
    runtime, states = _runtime(
        {"sensor.car_soc": "40", "binary_sensor.car_plugged": "on",
         "sensor.wallbox_connector": "Preparing", "sensor.wallbox_energy": "100"}
    )
    assert runtime.build_request(NOW).soc_pct == 40.0
    assert runtime.soc_source == SOC_FROM_CAR

    states.values.update(
        {"sensor.car_soc": "unavailable", "binary_sensor.car_plugged": "unavailable",
         "sensor.wallbox_connector": "Charging", "sensor.wallbox_energy": "105"}
    )
    request = runtime.build_request(NOW + timedelta(hours=1))

    assert request.soc_pct == 60.0
    assert runtime.soc_source == SOC_ESTIMATED


def test_unplugging_forgets_the_soc_the_car_had_on_the_cable():
    runtime, states = _runtime(
        {"sensor.car_soc": "40", "binary_sensor.car_plugged": "on",
         "sensor.wallbox_connector": "Preparing"}
    )
    runtime.build_request(NOW)
    states.values.update(
        {"sensor.car_soc": "unavailable", "binary_sensor.car_plugged": "unavailable",
         "sensor.wallbox_connector": "Available"}
    )
    assert runtime.build_request(NOW + timedelta(hours=1)) is None
    assert runtime.last_request_issue == "soc_unavailable"

    states.values["sensor.wallbox_connector"] = "Preparing"
    request = runtime.build_request(NOW + timedelta(hours=8))

    assert request.soc_pct == 0.0
    assert runtime.soc_source == SOC_ASSUMED_EMPTY


def test_a_car_that_stopped_drawing_counts_as_full():
    runtime, _ = _runtime(
        {"sensor.car_soc": "unavailable", "sensor.wallbox_connector": "SuspendedEV",
         "number.car_limit": "80"},
        {**OPTIONS, "ev_charge_limit_entity": "number.car_limit"},
    )

    request = runtime.build_request(NOW)

    assert request.soc_pct == 80.0
    assert runtime.soc_source == SOC_CAR_FULL


def test_the_wallbox_connector_counts_when_the_car_cable_sensor_is_silent():
    runtime, _ = _runtime(
        {"sensor.car_soc": "35", "binary_sensor.car_plugged": "unavailable",
         "sensor.wallbox_connector": "Charging"}
    )

    assert runtime.build_request(NOW).plugged_in is True


def test_an_unplugged_car_without_soc_gets_no_plan():
    runtime, _ = _runtime(
        {"sensor.car_soc": "unavailable", "binary_sensor.car_plugged": "off",
         "sensor.wallbox_connector": "Available"}
    )

    assert runtime.build_request(NOW) is None
    assert runtime.last_request_issue == "soc_unavailable"


def test_a_long_silence_notifies_once_and_clears_when_the_soc_returns():
    runtime, states = _runtime(
        {"sensor.car_soc": "unavailable", "sensor.wallbox_connector": "Preparing"}
    )
    pn = "homeassistant.components.persistent_notification"
    with patch(f"{pn}.async_create") as create, patch(f"{pn}.async_dismiss") as dismiss:
        runtime.build_request(NOW)
        runtime.build_request(NOW + timedelta(minutes=29))
        assert create.call_count == 0
        runtime.build_request(NOW + timedelta(minutes=31))
        runtime.build_request(NOW + timedelta(minutes=45))
        assert create.call_count == 1

        states.values["sensor.car_soc"] = "55"
        runtime.build_request(NOW + timedelta(hours=1))
        assert dismiss.call_count == 1


def test_a_long_silence_is_pushed_to_the_configured_phone():
    calls = []

    async def async_call(domain, service, data):
        calls.append((domain, service, data["title"]))

    hass = SimpleNamespace(
        states=_States({"sensor.car_soc": "unavailable", "sensor.wallbox_connector": "Preparing"}),
        data={},
        services=SimpleNamespace(async_call=async_call),
    )
    tasks = []
    hass.async_create_task = lambda coro, *a, **k: tasks.append(coro)
    runtime = EvRuntime(hass, "entry", {**OPTIONS, "ev_notify_service": "notify.mobile_app_phone"})
    pn = "homeassistant.components.persistent_notification"
    with patch(f"{pn}.async_create"), patch(f"{pn}.async_dismiss"):
        runtime.build_request(NOW)
        runtime.build_request(NOW + timedelta(minutes=31))
    import asyncio

    assert len(tasks) == 1
    asyncio.run(tasks[0])
    assert calls == [("notify", "mobile_app_phone", "OIG: chybí stav baterie auta")]
