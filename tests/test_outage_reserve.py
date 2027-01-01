"""Full battery ahead of the ČHMÚ warnings that may bring the grid down."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.oig_cloud.battery_forecast.economic_planner import (
    REASON_EV_ON_BACKUP,
    REASON_OUTAGE_RESERVE,
    build_planner_decision_trace,
    plan_battery_schedule,
)
from custom_components.oig_cloud.battery_forecast.economic_planner_types import PlannerInputs
from custom_components.oig_cloud.battery_forecast.planning import (
    forecast_update as forecast_update_module,
)
from custom_components.oig_cloud.battery_forecast.planning.outage_reserve import (
    outage_warnings,
    reserve_per_slot,
)
from custom_components.oig_cloud.battery_forecast.types import CBBMode

NOW = datetime.fromisoformat("2027-01-01T08:00:00+01:00")
ON = {"outage_reserve_enabled": True}
YELLOW = {**ON, "outage_reserve_level": "yellow"}
GRID = "Možné komplikace v energetice, lesním hospodářství a dopravě."
UPS = CBBMode.HOME_UPS.value


def _warning(event: str, level: int, description: str = "", **changes) -> dict[str, Any]:
    return {
        "event": event,
        "severity_level": level,
        "description": description,
        "onset": "2027-01-01T20:00:00+01:00",
        "expires": "2027-01-02T13:00:00+01:00",
        **changes,
    }


def _data(*warnings: dict[str, Any], **changes) -> dict[str, Any]:
    return {
        "district": "2109",
        "last_update": "2027-01-01T07:30:00+01:00",
        "local_warnings": list(warnings),
        **changes,
    }


# --- which warnings count ---------------------------------------------------


@pytest.mark.parametrize(
    "event",
    [
        "Velmi silný vítr",
        "Velmi silné bouřky",
        "Silná ledovka",
        "Silná námraza",
        "Silné sněžení",
        "Velmi rizikové sněhové jevy",
    ],
)
def test_orange_weather_that_breaks_lines_counts(event) -> None:
    assert [w.event for w in outage_warnings(ON, _data(_warning(event, 3)), NOW)] == [event]


@pytest.mark.parametrize(
    "event",
    ["Velmi vysoké teploty", "Vysoké riziko požárů", "Povodňová pohotovost", "Velmi vydatný déšť"],
)
def test_other_orange_weather_does_not(event) -> None:
    assert outage_warnings(ON, _data(_warning(event, 3, GRID)), NOW) == []


def test_yellow_counts_only_when_asked_for_and_only_when_it_concerns_the_grid() -> None:
    wind = _warning("Silný vítr", 2, GRID)
    dusting = _warning("Nová sněhová pokrývka", 2, "Komplikace v dopravě.")

    assert outage_warnings(ON, _data(wind, dusting), NOW) == []
    assert [w.event for w in outage_warnings(YELLOW, _data(wind, dusting), NOW)] == [
        "Silný vítr"
    ]


def test_the_reserve_is_off_by_default() -> None:
    assert outage_warnings({}, _data(_warning("Velmi silný vítr", 3)), NOW) == []


@pytest.mark.parametrize("data", [None, {}, "junk", _data(_warning("Velmi silný vítr", 3), district=None)])
def test_data_without_a_known_district_are_not_trusted(data) -> None:
    assert outage_warnings(ON, data, NOW) == []


def test_a_warning_that_is_over_does_not_count() -> None:
    over = _warning("Velmi silný vítr", 3, expires="2027-01-01T07:59:00+01:00")

    assert outage_warnings(ON, _data(over), NOW) == []


def test_until_further_notice_lasts_only_while_the_bulletin_is_fresh() -> None:
    warning = _warning("Velmi silný vítr", 3, expires="")

    assert len(outage_warnings(ON, _data(warning), NOW)) == 1
    stale = _data(warning, last_update="2026-12-30T07:30:00+01:00")
    assert outage_warnings(ON, stale, NOW) == []


# --- which slots want it ----------------------------------------------------


def _slots(start: str, count: int, price: float = 5.0) -> list[dict[str, Any]]:
    first = datetime.fromisoformat(start)
    return [
        {"time": (first + timedelta(minutes=15 * i)).isoformat(), "price": price}
        for i in range(count)
    ]


def test_the_battery_is_wanted_full_from_two_hours_before_to_the_end() -> None:
    warnings = outage_warnings(ON, _data(_warning("Velmi silný vítr", 3)), NOW)
    spot = _slots("2027-01-01T08:00:00+01:00", 36 * 4)

    reserve = reserve_per_slot(warnings, spot, 15.36)

    wanted = [spot[i]["time"][:16] for i, kwh in enumerate(reserve) if kwh]
    assert wanted[0] == "2027-01-01T17:45"  # full when it ends, at 18:00
    assert wanted[-1] == "2027-01-02T12:45"
    assert set(reserve) == {0.0, 15.36}


def test_no_reserve_when_no_slot_wants_any() -> None:
    warnings = outage_warnings(ON, _data(_warning("Velmi silný vítr", 3)), NOW)

    assert reserve_per_slot(warnings, _slots("2027-01-01T08:00:00+01:00", 8), 15.36) is None
    assert reserve_per_slot([], _slots("2027-01-01T20:00:00+01:00", 8), 15.36) is None


# --- what the planner does with it ------------------------------------------


def _inputs(reserve: list[float] | None, prices: list[float], **changes) -> PlannerInputs:
    n = len(prices)
    values: dict[str, Any] = {
        "current_soc_kwh": 8.0,
        "max_capacity_kwh": 15.36,
        "hw_min_kwh": 4.6,
        "planning_min_percent": 30.0,
        "charge_rate_kw": 2.6,
        "intervals": [{"index": i} for i in range(n)],
        "prices": prices,
        "solar_forecast": [0.0] * n,
        "load_forecast": [0.2] * n,
        "battery_wear_czk_per_kwh": 0.4,
        "reserve_kwh": reserve,
    }
    return PlannerInputs(**{**values, **changes})


# Night cheap, then dear until the end; the storm takes the last twelve hours.
PRICES = [2.0] * 24 + [6.0] * 24 + [9.0] * 48
STORM = [0.0] * 48 + [15.36] * 48


def test_the_battery_is_full_through_the_whole_warning() -> None:
    result = plan_battery_schedule(_inputs(STORM, PRICES))

    assert min(s.soc_kwh for s in result.states[48:]) == pytest.approx(15.36)
    without = plan_battery_schedule(_inputs(None, PRICES))
    assert min(s.soc_kwh for s in without.states[48:]) < 10.0


def test_it_is_bought_in_the_cheap_hours() -> None:
    result = plan_battery_schedule(_inputs(STORM, PRICES))

    charged = [
        i
        for i, (before, after) in enumerate(zip(result.states, result.states[1:]), start=1)
        if after.soc_kwh > before.soc_kwh + 1e-6
    ]
    assert charged and max(charged) < 24


def test_a_reserve_out_of_reach_is_approached_at_full_rate() -> None:
    storm_in_an_hour = [0.0] * 4 + [15.36] * 92

    result = plan_battery_schedule(_inputs(storm_in_an_hour, PRICES))

    assert result.modes[:12] == [UPS] * 12
    assert result.states[-1].soc_kwh == pytest.approx(15.36)


def test_it_goes_back_to_saving_after_the_warning() -> None:
    storm = [15.36] * 40 + [0.0] * 56

    result = plan_battery_schedule(_inputs(storm, PRICES, current_soc_kwh=15.0))

    assert UPS not in result.modes[60:]
    assert result.states[-1].soc_kwh < 10.0


def test_the_plan_says_why_and_does_not_show_the_penalty_as_money() -> None:
    inputs = _inputs(STORM, PRICES)

    result = plan_battery_schedule(inputs)

    trace = build_planner_decision_trace(result.decisions, inputs)
    assert REASON_OUTAGE_RESERVE in {entry["reason"] for entry in trace}
    assert all(cost is None or cost < 50 for cost in result.home1_extra_costs)
    assert result.total_cost < 500


def test_a_reserve_of_the_wrong_length_is_refused() -> None:
    with pytest.raises(ValueError, match="lengths must match"):
        _inputs([1.0], PRICES)


# --- together with HOLD, the breaker and the car (2.5.0) ---------------------

ALL_ACTIONS = {"discharge", "charge", "hold"}


def test_the_reserve_is_kept_by_ups_not_by_hold() -> None:
    """The box caps bat_min at 95 %, so HOLD would let a full battery sink."""
    result = plan_battery_schedule(_inputs(STORM, PRICES, action_set=ALL_ACTIONS))

    assert result.modes[48:] == [UPS] * 48
    assert min(s.soc_kwh for s in result.states[48:]) == pytest.approx(15.36)


def test_a_breaker_taken_by_the_car_holds_the_reserve_in_home_1() -> None:
    allowed = [True] * 60 + [False] * 8 + [True] * 28

    result = plan_battery_schedule(
        _inputs(STORM, PRICES, action_set=ALL_ACTIONS, ups_allowed=allowed)
    )

    assert UPS not in result.modes[60:68]
    assert min(s.soc_kwh for s in result.states[48:]) == pytest.approx(15.36)


def test_hold_still_saves_outside_the_warning() -> None:
    """The reserve changes only its own slots."""
    storm = [0.0] * 92 + [0.0] * 4
    with_zero_reserve = plan_battery_schedule(_inputs(storm, PRICES, action_set=ALL_ACTIONS))
    without = plan_battery_schedule(_inputs(None, PRICES, action_set=ALL_ACTIONS))

    assert with_zero_reserve.modes == without.modes
    assert with_zero_reserve.total_cost == pytest.approx(without.total_cost)


def test_the_car_stays_the_reason_where_it_needs_ups() -> None:
    required = [False] * 60 + [True] * 4 + [False] * 32
    inputs = _inputs(STORM, PRICES, ups_required=required)

    trace = build_planner_decision_trace(plan_battery_schedule(inputs).decisions, inputs)

    by_slot = {i: entry["reason"] for entry in trace for i in entry["charge_intervals"]}
    assert {by_slot[i] for i in range(60, 64)} == {REASON_EV_ON_BACKUP}
    assert by_slot[59] == by_slot[64] == REASON_OUTAGE_RESERVE


# --- from the live system to the planner ------------------------------------


def _run(monkeypatch, options: dict[str, Any], warning_data: Any) -> tuple[Any, dict]:
    captured = []

    def capture(inputs):
        captured.append(inputs)
        return plan_battery_schedule(inputs)

    monkeypatch.setattr(forecast_update_module, "plan_battery_schedule", capture)
    monkeypatch.setattr(dt_util, "now", lambda *_: NOW)
    sensor = SimpleNamespace(
        _config_entry=SimpleNamespace(options=options),
        _charging_metrics={},
        coordinator=SimpleNamespace(chmu_warning_data=warning_data),
        _plan_lock_until=None,
        _plan_lock_modes={},
        _log_rate_limited=lambda *_a, **_k: None,
        _get_solar_forecast=lambda: {},
        _create_mode_recommendations=lambda *_a, **_k: [],
    )
    spot = _slots("2027-01-01T08:00:00+01:00", 36 * 4)
    timeline, _, _ = forecast_update_module._run_planner(
        sensor,
        spot,
        spot,
        [0.2] * len(spot),
        [0.0] * len(spot),
        8.0,
        15.36,
        forecast_update_module.BoxFloorSnapshot(
            entity_id="sensor.bat_min",
            percent=30.0,
            reason_class=forecast_update_module.BAT_MIN_OK,
            raw_state="30",
            last_updated=None,
            local_mode=True,
        ),
    )
    return captured[0], {"timeline": timeline, **sensor._charging_metrics}


def test_a_warning_reaches_the_plan_and_the_sensor(monkeypatch) -> None:
    inputs, seen = _run(monkeypatch, ON, _data(_warning("Velmi silný vítr", 3)))

    assert max(inputs.reserve_kwh) == 15.36
    assert seen["outage_reserve_warnings"][0]["event"] == "Velmi silný vítr"
    assert seen["outage_reserve_warnings"][0]["full_from"].startswith("2027-01-01T18:00")
    storm = [t for t in seen["timeline"] if "2027-01-01T18:00" <= t["timestamp"] < "2027-01-02T13:00"]
    assert min(t["battery_soc"] for t in storm) >= 15.3
    assert any("výstraze ČHMÚ" in str(t.get("decision_reason")) for t in seen["timeline"])


@pytest.mark.parametrize("broken", [_data({"event": "Velmi silný vítr", "severity_level": "x"}), _data(7)])
def test_broken_warning_data_do_not_cost_the_plan(monkeypatch, broken) -> None:
    inputs, seen = _run(monkeypatch, ON, broken)

    assert inputs.reserve_kwh is None
    assert seen["outage_reserve_warnings"] == []
    assert seen["timeline"]


def test_turned_off_the_plan_is_the_same_as_without_a_warning(monkeypatch) -> None:
    with_warning = _run(monkeypatch, {}, _data(_warning("Velmi silný vítr", 3)))
    without = _run(monkeypatch, {}, None)

    assert with_warning == without
