from __future__ import annotations

import pytest
from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.oig_cloud.battery_forecast import economic_planner as ep
from custom_components.oig_cloud.battery_forecast.economic_planner_types import PlannerInputs
from custom_components.oig_cloud.battery_forecast.types import DEFAULT_EFFICIENCY
from custom_components.oig_cloud.api import planning_api
from custom_components.oig_cloud.battery_forecast.planning import auto_switch
from custom_components.oig_cloud.battery_forecast.planning import forecast_update
from custom_components.oig_cloud.battery_forecast.timeline.planner import (
    build_planner_timeline,
)
from custom_components.oig_cloud.const import DOMAIN


def _inputs(**overrides) -> PlannerInputs:
    values = {
        "current_soc_kwh": 5.0,
        "max_capacity_kwh": 10.0,
        "hw_min_kwh": 1.0,
        "planning_min_percent": 40.0,
        "charge_rate_kw": 2.6,
        "intervals": [{"index": 0}],
        "prices": [1.0],
        "solar_forecast": [0.0],
        "load_forecast": [0.0],
        "export_prices": [10.0],
        "battery_wear_czk_per_kwh": 0.5,
        "action_set": {"export"},
        "export_kwh_per_slot": 5.0,
    }
    values.update(overrides)
    return PlannerInputs(**values)


def test_export_respects_slot_cap_floor_and_charges_discharge_wear() -> None:
    inputs = _inputs()

    result = ep.plan_battery_schedule(inputs)
    state = result.states[0]
    expected_export = (inputs.current_soc_kwh - inputs.planning_min_kwh) * DEFAULT_EFFICIENCY

    assert state.battery_action == "export"
    assert state.mode == ep._HOME_1
    assert state.grid_export_kwh == pytest.approx(expected_export)
    assert state.grid_export_kwh <= inputs.export_kwh_per_slot
    assert state.soc_kwh == pytest.approx(inputs.planning_min_kwh)
    assert state.cost_czk == pytest.approx(
        -state.grid_export_kwh * inputs.export_prices[0]
        + (inputs.current_soc_kwh - state.soc_kwh) * inputs.battery_wear_czk_per_kwh
    )


def test_export_action_is_only_available_when_enabled() -> None:
    inputs = _inputs(action_set={"discharge", "charge"}, export_prices=[1000.0])

    state = ep.plan_battery_schedule(inputs).states[0]

    assert state.battery_action != "export"
    assert state.grid_export_kwh == pytest.approx(0.0)


def test_simulator_wires_prices_costs_and_slot_limited_capabilities() -> None:
    common = dict(
        prices=[1.0],
        solar=[0.0],
        consumption=[0.0],
        soc_start_kwh=5.0,
        defaults={"max_capacity_kwh": 10.0, "hw_min_kwh": 1.0,
                  "planning_min_percent": 20.0, "charge_rate_kw": 2.6},
    )
    cloud = planning_api._build_planner_inputs(
        **common,
        config_overrides={
            "battery_hold_planning": True,
            "battery_export_planning": True,
            "proxy_export_limit_w": 4000,
        },
    )
    assert cloud.action_set == {"discharge", "charge"}

    local = planning_api._build_planner_inputs(
        **common,
        config_overrides={
            "control_via_proxy": True,
            "local_route_available": True,
            "battery_hold_planning": True,
            "battery_export_planning": True,
            "proxy_export_limit_w": 4000,
            "bat_min_change_cost_czk": 0.3,
        },
        export_prices=[8.0],
    )
    assert local.action_set == {"discharge", "charge", "hold", "export"}
    assert local.export_kwh_per_slot == pytest.approx(1.0)
    assert local.export_prices == [8.0]
    assert local.bat_min_change_cost_czk == pytest.approx(0.3)


def test_forecast_capabilities_require_local_route_flags_and_no_cooldown(monkeypatch):
    import custom_components.oig_cloud.control.proxy_control as pc

    entry = SimpleNamespace(options={})
    sensor = SimpleNamespace(_config_entry=entry, _hass=object())
    monkeypatch.setattr(pc, "control_enabled", lambda _entry: True)
    monkeypatch.setattr(pc, "local_route_available", lambda *_args: True)
    monkeypatch.setattr(
        forecast_update,
        "controller_for_sensor",
        lambda _sensor: SimpleNamespace(capabilities_disabled=False),
    )

    assert forecast_update._planner_action_capabilities(sensor, {}) == (
        {"discharge", "charge"},
        0.0,
    )
    enabled, limit = forecast_update._planner_action_capabilities(
        sensor,
        {
            "battery_hold_planning": True,
            "battery_export_planning": True,
            "proxy_export_limit_w": 3200,
        },
    )
    assert enabled == {"discharge", "charge", "hold", "export"}
    assert limit == 3200

    monkeypatch.setattr(pc, "local_route_available", lambda *_args: False)
    assert forecast_update._planner_action_capabilities(
        sensor,
        {
            "battery_hold_planning": True,
            "battery_export_planning": True,
            "proxy_export_limit_w": 3200,
        },
    )[0] == {"discharge", "charge"}

    monkeypatch.setattr(pc, "local_route_available", lambda *_args: True)
    monkeypatch.setattr(
        forecast_update,
        "controller_for_sensor",
        lambda _sensor: SimpleNamespace(capabilities_disabled=True),
    )
    assert forecast_update._planner_action_capabilities(
        sensor,
        {
            "battery_hold_planning": True,
            "battery_export_planning": True,
            "proxy_export_limit_w": 3200,
        },
    )[0] == {"discharge", "charge"}


@pytest.mark.asyncio
async def test_export_lifecycle_uses_planned_cap_and_stops_at_contiguous_run_end(
    monkeypatch,
):
    import custom_components.oig_cloud.control.proxy_control as pc

    now = datetime(2026, 11, 30, 12, 2, tzinfo=timezone.utc)
    calls = []
    manager = SimpleNamespace(active=False, stop_in_progress=False)

    async def service_call(domain, service, data, blocking=False):
        calls.append((domain, service, data, blocking))
        manager.active = True

    hass = SimpleNamespace(
        data={DOMAIN: {"entry": {"battery_export": manager}}},
        states=SimpleNamespace(
            get=lambda _entity: SimpleNamespace(state="Home 1")
        ),
        services=SimpleNamespace(async_call=service_call),
    )
    entry = SimpleNamespace(
        entry_id="entry",
        options={
            "battery_export_planning": True,
            "control_via_proxy": True,
            "proxy_export_limit_w": 4000,
        },
    )
    sensor = SimpleNamespace(_hass=hass, _config_entry=entry, _box_id="123")
    monkeypatch.setattr(pc, "control_enabled", lambda _entry: True)
    monkeypatch.setattr(pc, "local_route_available", lambda *_args: True)
    timeline = [
        {
            "time": "2026-11-30T12:00:00+00:00",
            "battery_action": "export",
            "battery_export_power_w": 9000,
        },
        {
            "time": "2026-11-30T12:15:00+00:00",
            "battery_action": "export",
            "battery_export_power_w": 2500,
        },
        {
            "time": "2026-11-30T12:30:00+00:00",
            "battery_action": "discharge",
            "battery_export_power_w": 0,
        },
    ]

    await auto_switch._start_planned_export(sensor, now, timeline)

    assert len(calls) == 1
    domain, service, data, blocking = calls[0]
    assert (domain, service, blocking) == (DOMAIN, "battery_export", True)
    assert data["limit"] == 4000
    assert data["until"] == datetime(2026, 11, 30, 12, 30, tzinfo=timezone.utc)
    assert data["acknowledgement"] is True and data["warning"] is True


@pytest.mark.asyncio
async def test_leaving_export_requests_manager_stop(monkeypatch):
    stops = []

    class _Manager:
        active = True

        async def async_request_stop(self, reason):
            stops.append(reason)

    now = datetime(2026, 11, 30, 12, 17, tzinfo=timezone.utc)
    manager = _Manager()
    entry = SimpleNamespace(entry_id="entry")
    hass = SimpleNamespace(data={DOMAIN: {"entry": {"battery_export": manager}}})
    sensor = SimpleNamespace(_hass=hass, _config_entry=entry)
    monkeypatch.setattr(auto_switch, "controller_for_sensor", lambda _sensor: None)

    await auto_switch._apply_planned_battery_action(
        sensor,
        now,
        [{"time": "2026-11-30T12:15:00+00:00", "battery_action": "discharge"}],
    )

    assert stops == ["planner action changed"]


def test_export_plan_exposes_battery_export_energy_separately_from_pv() -> None:
    inputs = _inputs(
        action_set={"export"},
        export_kwh_per_slot=0.5,
        solar_forecast=[0.0],
        load_forecast=[0.0],
    )
    state = ep.plan_battery_schedule(inputs).states[0]

    assert state.battery_action == "export"
    assert state.battery_export_kwh == pytest.approx(0.5)


def test_timeline_simulates_hold_and_bounded_export_actions() -> None:
    timeline = build_planner_timeline(
        modes=[ep._HOME_1, ep._HOME_1],
        spot_prices=[
            {"time": "2026-11-30T12:00:00+00:00", "price": 2.0},
            {"time": "2026-11-30T12:15:00+00:00", "price": 2.0},
        ],
        export_prices=[
            {"time": "2026-11-30T12:00:00+00:00", "price": 5.0},
            {"time": "2026-11-30T12:15:00+00:00", "price": 5.0},
        ],
        solar_forecast={},
        load_forecast=[1.0, 0.0],
        current_capacity=5.0,
        max_capacity=10.0,
        hw_min_capacity=1.0,
        efficiency=DEFAULT_EFFICIENCY,
        home_charge_rate_kw=2.6,
        battery_actions=["hold", "export"],
        battery_export_power_w=[0.0, 2000.0],
        planning_min_capacity=4.0,
    )

    assert timeline[0]["battery_action"] == "hold"
    assert timeline[0]["battery_soc"] == pytest.approx(5.0)
    assert timeline[0]["grid_import"] == pytest.approx(1.0)
    assert timeline[1]["battery_action"] == "export"
    assert timeline[1]["battery_export_power_w"] == pytest.approx(2000.0)
    assert timeline[1]["grid_export"] == pytest.approx(0.5)
    assert timeline[1]["battery_soc"] >= 4.0
