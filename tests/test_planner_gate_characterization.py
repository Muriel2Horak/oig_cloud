"""Paths of the battery planner that must survive a failing or reordered helper."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.oig_cloud.battery_forecast.planning import auto_switch
from custom_components.oig_cloud.battery_forecast.planning import (
    forecast_update as forecast_update_module,
)
from custom_components.oig_cloud.control import proxy_control as pc
from tests.test_auto_switch_regressions import switch_runtime  # noqa: F401  (fixture)
from tests.test_ev_backup_guard import _backup_runtime
from tests.test_forecast_update import (
    DummySensor,
    RecordingPlannerEmitter,
    _configure_planner_runtime,
)

NOW = datetime(2026, 12, 20, 12, 7, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_failed_breaker_limit_keeps_the_configured_charge_current(
    switch_runtime, monkeypatch  # noqa: F811
):
    runtime = _backup_runtime(switch_runtime, 11.0, mode="Home UPS")
    runtime.state.last_changed = runtime.clock.now - timedelta(minutes=3)
    monkeypatch.setattr(pc, "ups_charge_current", lambda *_a: 125)
    monkeypatch.setattr(pc, "read_proxy_number", lambda *_a, **_k: 50.0)

    def fail(*_args):
        raise RuntimeError("no voltage")

    monkeypatch.setattr(auto_switch, "_car_limited_charge_amps", fail)

    assert await auto_switch.ensure_ups_charge_current(runtime.sensor, runtime.clock.now)
    assert runtime.calls[-1][3] == {"charge_current": 125, "acknowledgement": True}


@pytest.mark.asyncio
async def test_failed_price_forecast_keeps_the_published_prices(monkeypatch, caplog):
    spot, export = [{"time": "a", "price": 1.0}], [{"time": "a", "price": 0.5}]

    class _Helper:
        def __init__(self, *_args):
            pass

        async def get_adaptive_load_prediction(self):
            return None

    async def fetch(*_args):
        return spot, export

    async def load(*_args):
        return [0.25]

    async def fail(*_args):
        raise RuntimeError("no forecast")

    monkeypatch.setattr(forecast_update_module, "AdaptiveConsumptionHelper", _Helper)
    monkeypatch.setattr(forecast_update_module, "_ensure_capacity", lambda _s: (5.0, 10.0, 2.0))
    monkeypatch.setattr(forecast_update_module, "_should_defer_for_load_data", lambda *_a: False)
    monkeypatch.setattr(forecast_update_module, "_fetch_prices", fetch)
    monkeypatch.setattr(forecast_update_module, "_build_load_forecast", load)
    monkeypatch.setattr(forecast_update_module, "async_apply_price_forecast", fail)
    sensor = SimpleNamespace(
        hass=None,
        _hass=None,
        _box_id="1",
        _get_load_avg_sensors=lambda: {},
        _get_solar_forecast=lambda: {},
    )

    with caplog.at_level(logging.WARNING):
        prepared = await forecast_update_module._prepare_forecast_inputs(sensor, NOW)

    assert prepared is not None
    assert prepared[3] is spot
    assert prepared[4] is export
    assert "Price forecast skipped: no forecast" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"flex_priority": "ev,boiler,battery"}, ["flex", "run", "apply"]),
        ({"flex_priority": "battery,ev,boiler"}, ["run", "flex [1.5, 0.0]", "apply"]),
        # A car on the backup output goes first whatever the priority.
        (
            {"flex_priority": "battery,ev,boiler", "ev_on_backup_circuit": True},
            ["flex", "run", "apply"],
        ),
    ],
)
async def test_priority_decides_whether_the_car_plans_before_the_battery(
    monkeypatch, options, expected
):
    order: list[str] = []
    sensor = DummySensor()
    _configure_planner_runtime(
        monkeypatch,
        sensor,
        fixed_now=NOW,
        planner_result=([{"grid_charge_kwh": 1.5}, {"grid_charge_kwh": None}], {}, []),
        emitter=RecordingPlannerEmitter(order=[]),
        order=order,
    )
    sensor._config_entry.options = options

    def flex(_sensor, *, battery_ups_kwh=None, **_kwargs):
        order.append("flex" if battery_ups_kwh is None else f"flex {battery_ups_kwh}")

    monkeypatch.setattr(forecast_update_module, "_safe_flex", flex)

    await forecast_update_module.async_update(sensor)

    assert order == expected
