from __future__ import annotations

import pytest

from custom_components.oig_cloud.battery_forecast import economic_planner as ep
from custom_components.oig_cloud.battery_forecast.economic_planner_types import PlannerInputs
from custom_components.oig_cloud.battery_forecast.types import (
    CBBMode,
    DEFAULT_CHARGE_EFFICIENCY,
)


def _inputs(**overrides) -> PlannerInputs:
    values = {
        "current_soc_kwh": 5.0,
        "max_capacity_kwh": 10.0,
        "hw_min_kwh": 2.0,
        "planning_min_percent": 20.0,
        "charge_rate_kw": 2.6,
        "intervals": [{"index": 0}],
        "prices": [1.0],
        "solar_forecast": [0.0],
        "load_forecast": [1.0],
    }
    values.update(overrides)
    return PlannerInputs(**values)


def test_hold_uses_grid_for_load_and_only_stores_pv_surplus() -> None:
    inputs = _inputs(action_set={"hold"}, solar_forecast=[4.0], load_forecast=[1.0])

    new_soc, grid_import, grid_export = ep._simulate_action(
        inputs.current_soc_kwh, 4.0, 1.0, inputs, "hold"
    )

    assert new_soc == pytest.approx(5.0 + 3.0 * DEFAULT_CHARGE_EFFICIENCY)
    assert grid_import == pytest.approx(0.0)
    assert grid_export == pytest.approx(0.0)


def test_hold_never_discharges_or_grid_charges_and_is_exposed_separately_from_mode() -> None:
    inputs = _inputs(action_set={"hold"})

    result = ep.plan_battery_schedule(inputs)

    assert result.modes == [CBBMode.HOME_I.value]
    assert result.states[0].battery_action == "hold"
    assert result.states[0].soc_kwh == pytest.approx(inputs.current_soc_kwh)
    assert result.states[0].grid_import_kwh == pytest.approx(1.0)


def test_hold_boundary_cost_is_charged_in_either_direction() -> None:
    inputs = _inputs(bat_min_change_cost_czk=3.25)

    assert ep._transition_cost_for_inputs("hold", "discharge", 2.0, inputs, ep._switch_cost) == 3.25
    assert ep._transition_cost_for_inputs("discharge", "hold", 2.0, inputs, ep._switch_cost) == 3.25


def test_default_action_set_is_the_legacy_pair() -> None:
    inputs = _inputs()

    assert inputs.action_set == {"discharge", "charge"}
    assert ep.plan_battery_schedule(inputs).states[0].battery_action == "discharge"


def test_a_hold_in_progress_is_not_entered_again_at_the_first_slot() -> None:
    """Each 15-minute replan starts from what the executor holds; charging the
    HOLD entry again on every run would drift the plan out of HOLD."""
    from custom_components.oig_cloud.battery_forecast import economic_planner as ep

    fresh = _inputs(action_set={"discharge", "charge", "hold"}, bat_min_change_cost_czk=0.5)
    holding = _inputs(
        action_set={"discharge", "charge", "hold"},
        bat_min_change_cost_czk=0.5,
        current_battery_action="hold",
    )
    switch = ep._no_switch_cost
    assert ep._transition_cost_for_inputs(None, "hold", 5.0, fresh, switch) == 0.5
    assert ep._transition_cost_for_inputs(None, "hold", 5.0, holding, switch) == 0.0
    assert ep._transition_cost_for_inputs(None, "discharge", 5.0, holding, switch) == 0.5
