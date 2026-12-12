"""The car on the backup output is not house load.

Box 2206237016, 22.-29. 11. 2026: the wallbox hangs on the backup output and the
car charges only in Home UPS, from the grid. The load profile learned from the
backup output anyway: 117 kWh of the week's 346 kWh backup load was the car, and
the profile expected 1.8 kWh/h at 01:00-04:00 when the house drew 0.5-0.8.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.oig_cloud.battery_forecast.data import (
    adaptive_consumption as adaptive_module,
)
from custom_components.oig_cloud.battery_forecast.data.house_load import (
    backup_ev_power_entity,
    house_watts,
    kw_per_unit,
    subtract_hourly,
)
from custom_components.oig_cloud.battery_forecast.sensors import sensor_lifecycle
from custom_components.oig_cloud.entities import adaptive_load_profiles_sensor

WALLBOX = "sensor.wallbox_garaz_nabijeci_vykon"
ON_BACKUP = {"ev_on_backup_circuit": True, "ev_charger_power_entity": WALLBOX}
NIGHT = datetime(2026, 11, 28, 1, 0, tzinfo=timezone.utc)


class _States:
    def __init__(self, states):
        self._states = states

    def get(self, entity_id):
        return self._states.get(entity_id)


class _Hass:
    def __init__(self, states):
        self.states = _States(states)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _state(value, unit="kW"):
    return SimpleNamespace(state=str(value), attributes={"unit_of_measurement": unit})


def test_only_a_car_on_the_backup_output_is_subtracted():
    assert backup_ev_power_entity(ON_BACKUP) == WALLBOX
    assert backup_ev_power_entity({**ON_BACKUP, "ev_on_backup_circuit": False}) is None
    assert backup_ev_power_entity({"ev_on_backup_circuit": True}) is None
    assert backup_ev_power_entity(None) is None


def test_power_units():
    assert kw_per_unit("kW") == 1.0
    assert kw_per_unit("W") == pytest.approx(0.001)
    assert kw_per_unit(None) == 1.0


def test_night_charging_leaves_the_house_load():
    load = [(NIGHT, 1.85), (NIGHT + timedelta(hours=1), 0.62), (NIGHT + timedelta(hours=2), 11.3)]
    car = [(NIGHT, 1.2), (NIGHT + timedelta(hours=2), 11.5)]

    house = subtract_hourly(load, car)

    assert [kwh for _, kwh in house] == pytest.approx([0.65, 0.62, 0.0])
    assert [when for when, _ in house] == [when for when, _ in load]


def test_live_car_draw_is_not_a_load_jump():
    assert house_watts(11800.0, 11.09) == pytest.approx(710.0)
    assert house_watts(700.0, None) == 700.0
    assert house_watts(500.0, 11.0) == 0.0


def test_live_reading_without_the_car():
    hass = _Hass({WALLBOX: _state(11.09)})
    sensor = SimpleNamespace(_config_entry=SimpleNamespace(options=ON_BACKUP))
    assert sensor_lifecycle._house_live_watts(sensor, hass, 11800.0) == pytest.approx(710.0)

    off_backup = SimpleNamespace(_config_entry=SimpleNamespace(options={}))
    assert sensor_lifecycle._house_live_watts(off_backup, hass, 11800.0) == 11800.0


@pytest.mark.asyncio
async def test_today_correction_counts_the_house_only(monkeypatch):
    from homeassistant.components.recorder import statistics as rec_stats

    hour0, hour1 = NIGHT, NIGHT + timedelta(hours=1)

    def _stats(_hass, _start, _end, entities, *_a, **_k):
        assert WALLBOX in entities
        return {
            "sensor.oig_123_actual_aco_p": [
                {"start": hour0, "mean": 11800.0},
                {"start": hour1, "mean": 650.0},
            ],
            WALLBOX: [{"start": hour0, "mean": 11.09}, {"start": hour1, "mean": 0.0}],
        }

    monkeypatch.setattr(rec_stats, "statistics_during_period", _stats)
    hass = _Hass({WALLBOX: _state(0)})
    helper = adaptive_module.AdaptiveConsumptionHelper(hass, "123")
    helper.ev_power_entity = backup_ev_power_entity(ON_BACKUP)

    assert await helper.get_today_hourly_consumption() == pytest.approx([0.71, 0.65])


def _profile_sensor(monkeypatch, options):
    monkeypatch.setattr(
        "custom_components.oig_cloud.entities.base_sensor.resolve_box_id",
        lambda *_args, **_kwargs: "123",
    )
    monkeypatch.setattr(
        "custom_components.oig_cloud.sensors.SENSOR_TYPES_STATISTICS.SENSOR_TYPES_STATISTICS",
        {"adaptive_profiles": {"name_cs": "Profil"}},
    )
    hass = _Hass({WALLBOX: _state(0)})
    coordinator = SimpleNamespace(hass=hass, async_add_listener=lambda *_a, **_k: None)
    return adaptive_load_profiles_sensor.OigCloudAdaptiveLoadProfilesSensor(
        coordinator,
        "adaptive_profiles",
        SimpleNamespace(options=options),
        {"identifiers": {("oig_cloud", "123")}},
        hass=hass,
    )


@pytest.mark.asyncio
async def test_profile_history_without_the_car(monkeypatch):
    sensor = _profile_sensor(monkeypatch, ON_BACKUP)
    calls = []

    async def _series(entity_id, _start, _end, *, value_field):
        calls.append((entity_id, value_field))
        if entity_id == WALLBOX:
            # Read as W by the loader: 11.09 kW comes back as 0.01109.
            return [(NIGHT, 0.01109)]
        return [(NIGHT, 11.8), (NIGHT + timedelta(hours=1), 0.65)]

    sensor._load_hourly_series = _series
    series = await sensor._load_profile_hourly_series(
        "sensor.oig_123_actual_aco_p", NIGHT, NIGHT + timedelta(hours=2), value_field="mean"
    )

    assert [kwh for _, kwh in series] == pytest.approx([0.71, 0.65])
    assert (WALLBOX, "mean") in calls


@pytest.mark.asyncio
async def test_profile_history_untouched_without_a_car_on_backup(monkeypatch):
    sensor = _profile_sensor(monkeypatch, {})

    async def _series(entity_id, _start, _end, *, value_field):
        assert entity_id != WALLBOX
        return [(NIGHT, 11.8)]

    sensor._load_hourly_series = _series
    series = await sensor._load_profile_hourly_series(
        "sensor.oig_123_actual_aco_p", NIGHT, NIGHT + timedelta(hours=1), value_field="mean"
    )
    assert series == [(NIGHT, 11.8)]
