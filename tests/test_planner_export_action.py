from __future__ import annotations

import pytest

from custom_components.oig_cloud.battery_forecast import economic_planner as ep
from custom_components.oig_cloud.battery_forecast.economic_planner_types import PlannerInputs
from custom_components.oig_cloud.battery_forecast.types import DEFAULT_EFFICIENCY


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
