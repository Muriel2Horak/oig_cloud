"""Acting on the car's plan: switch, current, limit, heating before departure."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.oig_cloud.ev.calendar import EvDay
from custom_components.oig_cloud.ev.control import EvController, amps_for_power
from custom_components.oig_cloud.ev.precondition import decide_precondition

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 16, 22, 0, tzinfo=TZ)
DEPARTURE = datetime(2026, 11, 17, 6, 0, tzinfo=TZ)


class _States:
    def __init__(self, values):
        self.values = values

    def get(self, entity_id):
        if entity_id not in self.values:
            return None
        value = self.values[entity_id]
        state, attrs = value if isinstance(value, tuple) else (value, {})
        return SimpleNamespace(entity_id=entity_id, state=state, attributes=attrs)


class _Services:
    def __init__(self, states):
        self.calls = []
        self.states = states

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, dict(data)))


class _Runtime:
    def __init__(self, states, options, plan=None, day=None):
        self.hass = SimpleNamespace(states=_States(states))
        self.hass.services = _Services(self.hass.states)
        self.options = options
        self.last_plan = plan
        self.last_plugged = True
        self.next_day = day
        self.charge_override = None
        self.control_state = {}
        self.saved = 0

    def live_options(self):
        return dict(self.options)

    def raise_limit_for_trip(self):
        return bool(self.options.get("ev_raise_limit_for_trip"))

    def user_target_limit(self):
        return 0.0

    def set_car_limit(self):
        return False

    async def async_save(self):
        self.saved += 1


def _plan(charge_now, power_kw=11.0):
    return SimpleNamespace(charge_now=charge_now, slots=[SimpleNamespace(power_kw=power_kw)])


WALLBOX = {"ev_control_mode": "wallbox", "ev_switch_entity": "switch.wb"}


def _day(**kw):
    values = dict(day=date(2026, 11, 17), source="profile", departure=DEPARTURE, need_pct=40.0)
    values.update(kw)
    return EvDay(**values)


async def test_switch_follows_the_plan_and_waits_for_the_device():
    runtime = _Runtime({"switch.wb": "on"}, WALLBOX, plan=_plan(False), day=_day())
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    assert runtime.hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.wb"})]
    # The cloud has not answered yet: no second command.
    await ctl.async_apply(NOW + timedelta(minutes=1))
    assert len(runtime.hass.services.calls) == 1


async def test_a_change_by_someone_else_holds_until_departure():
    runtime = _Runtime({"switch.wb": "off"}, WALLBOX, plan=_plan(False), day=_day())
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)  # already off: remembered as ours
    assert runtime.hass.services.calls == []
    runtime.hass.states.values["switch.wb"] = "on"  # someone resumed it in the app
    await ctl.async_apply(NOW + timedelta(minutes=5))
    assert ctl.manual_hold_until == DEPARTURE
    assert runtime.hass.services.calls == []
    # Unplugging ends the hold.
    runtime.last_plugged = False
    await ctl.async_apply(NOW + timedelta(minutes=6))
    assert ctl.manual_hold_until is None


async def test_nothing_happens_in_plan_only_mode_or_when_unplugged():
    runtime = _Runtime({"switch.wb": "on"}, {"ev_control_mode": "none", "ev_switch_entity": "switch.wb"}, plan=_plan(False))
    await EvController(runtime).async_apply(NOW)
    runtime2 = _Runtime({"switch.wb": "on"}, WALLBOX, plan=_plan(False))
    runtime2.last_plugged = False
    await EvController(runtime2).async_apply(NOW)
    assert runtime.hass.services.calls == runtime2.hass.services.calls == []


async def test_current_follows_the_planned_power():
    options = {**WALLBOX, "ev_current_control": True, "ev_current_entity": "number.amps"}
    runtime = _Runtime({"switch.wb": "on", "number.amps": ("16", {"min": 6, "max": 16})}, options, plan=_plan(True, 6.0))
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    assert ("number", "set_value", {"entity_id": "number.amps", "value": 9}) in runtime.hass.services.calls
    assert ctl.last_current_a == 9


def test_amps_for_power_stays_in_range():
    assert amps_for_power(11.0, 3, 6, 16) == 16
    assert amps_for_power(2.0, 3, 6, 16) == 6
    assert amps_for_power(0.0, 3, 6, 16) == 6
    assert amps_for_power(3.7, 1, 6, 32) == 17


async def test_trip_raises_the_limit_and_restores_it_after():
    options = {"ev_charge_limit_entity": "number.limit", "ev_raise_limit_for_trip": True}
    runtime = _Runtime({"number.limit": "80"}, options, day=_day(source="trip", full_charge=True, need_pct=100))
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    assert runtime.control_state == {"restore_limit": 80.0}
    assert ("number", "set_value", {"entity_id": "number.limit", "value": 100}) in runtime.hass.services.calls
    runtime.hass.states.values["number.limit"] = "100"
    runtime.next_day = _day()  # after the trip
    await ctl.async_apply(NOW + timedelta(days=1))
    assert runtime.hass.services.calls[-1] == ("number", "set_value", {"entity_id": "number.limit", "value": 80.0})
    assert runtime.control_state == {}


async def test_stopping_the_integration_leaves_the_switch_alone():
    # A restart must not start a charge: the switch stays as it is.
    runtime = _Runtime({"switch.wb": "off"}, WALLBOX)
    await EvController(runtime).async_stop()
    assert runtime.hass.services.calls == []


async def test_heating_starts_once_before_a_cold_departure():
    options = {
        "ev_climate_entity": "climate.car",
        "ev_climate_when": "cold",
        "ev_outside_temp_entity": "weather.home",
        "ev_window_heating_entity": "switch.windows",
    }
    states = {
        "climate.car": ("off", {"hvac_modes": ["heat_cool", "off"]}),
        "weather.home": ("cloudy", {"temperature": 1.5}),
    }
    runtime = _Runtime(states, options, day=_day())
    ctl = EvController(runtime)
    await ctl.async_apply(DEPARTURE - timedelta(minutes=30))
    assert runtime.hass.services.calls == []
    assert ctl.last_precondition.reason == "waiting"
    await ctl.async_apply(DEPARTURE - timedelta(minutes=19))
    assert runtime.hass.services.calls == [
        ("climate", "set_temperature", {"entity_id": "climate.car", "temperature": 22.0, "hvac_mode": "heat_cool"}),
        ("switch", "turn_on", {"entity_id": "switch.windows"}),
    ]
    await ctl.async_apply(DEPARTURE - timedelta(minutes=10))
    assert len(runtime.hass.services.calls) == 2
    assert ctl.as_dict()["precondition"]["reason"] == "done"


@pytest.mark.parametrize(
    ("when", "outside", "day_choice", "plugged", "reason"),
    [
        ("off", 0.0, None, True, "not_wanted"),
        ("cold", 8.0, None, True, "warm"),
        ("cold", None, None, True, "no_temperature"),
        ("calendar", 0.0, None, True, "not_wanted"),
        ("calendar", 20.0, True, True, "start"),
        ("always", 20.0, False, True, "day_off"),
        ("always", 20.0, None, False, "unplugged"),
        ("always", 20.0, None, True, "start"),
    ],
)
def test_precondition_rules(when, outside, day_choice, plugged, reason):
    decision = decide_precondition(
        _day(precondition=day_choice),
        DEPARTURE - timedelta(minutes=5),
        when=when,
        minutes=20,
        cold_c=5.0,
        outside_c=outside,
        plugged=plugged,
        plugged_only=True,
        already_done_for=None,
    )
    assert decision.reason == reason
    assert decision.starts_at == DEPARTURE - timedelta(minutes=20)


def test_precondition_without_departure():
    decision = decide_precondition(
        None, NOW, when="always", minutes=20, cold_c=5, outside_c=0, plugged=True,
        plugged_only=True, already_done_for=None,
    )
    assert decision.reason == "no_departure"


async def test_an_inverted_pause_switch_and_an_input_boolean_work_too():
    options = {"ev_control_mode": "wallbox", "ev_switch_entity": "input_boolean.pause", "ev_switch_inverted": True}
    runtime = _Runtime({"input_boolean.pause": "off"}, options, plan=_plan(False), day=_day())
    await EvController(runtime).async_apply(NOW)
    assert runtime.hass.services.calls == [("input_boolean", "turn_on", {"entity_id": "input_boolean.pause"})]


async def test_an_unsupported_switch_domain_is_reported_not_called():
    options = {"ev_control_mode": "wallbox", "ev_switch_entity": "light.charger"}
    runtime = _Runtime({"light.charger": "on"}, options, plan=_plan(False), day=_day())
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    assert runtime.hass.services.calls == []
    assert "unsupported" in ctl.as_dict()["error"]


async def test_user_target_is_written_into_the_car_before_a_charge():
    options = {"ev_charge_limit_entity": "number.limit", "ev_target_limit_pct": 100, "ev_set_car_limit": True}
    runtime = _Runtime({"number.limit": ("80", {"min": 50, "max": 100, "step": 10})}, options, plan=_plan(True), day=_day())
    runtime.user_target_limit = lambda: 100.0
    runtime.set_car_limit = lambda: True
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    assert runtime.hass.services.calls == [("number", "set_value", {"entity_id": "number.limit", "value": 100.0})]
    # Not repeated while the car cloud has not answered.
    await ctl.async_apply(NOW + timedelta(minutes=2))
    assert len(runtime.hass.services.calls) == 1
    # The car put it back to 80 % after charging: set again at the next charge.
    await ctl.async_apply(NOW + timedelta(minutes=30))
    assert len(runtime.hass.services.calls) == 2


async def test_user_target_waits_for_a_charge_and_respects_the_step():
    options = {"ev_charge_limit_entity": "number.limit"}
    plan = SimpleNamespace(charge_now=False, next_start=NOW + timedelta(hours=3), slots=[SimpleNamespace(power_kw=0.0)])
    runtime = _Runtime({"number.limit": ("80", {"min": 50, "max": 100, "step": 10})}, options, plan=plan, day=_day())
    runtime.user_target_limit = lambda: 95.0
    runtime.set_car_limit = lambda: True
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    assert runtime.hass.services.calls == []  # no charge soon
    plan.next_start = NOW + timedelta(minutes=10)
    await ctl.async_apply(NOW)
    assert runtime.hass.services.calls == [("number", "set_value", {"entity_id": "number.limit", "value": 100.0})]


async def test_user_target_is_not_written_without_the_switch():
    options = {"ev_charge_limit_entity": "number.limit"}
    runtime = _Runtime({"number.limit": "80"}, options, plan=_plan(True), day=_day())
    runtime.user_target_limit = lambda: 100.0
    runtime.set_car_limit = lambda: False
    await EvController(runtime).async_apply(NOW)
    assert runtime.hass.services.calls == []


async def test_hold_ends_when_the_switch_is_back_where_the_plan_wants_it():
    runtime = _Runtime({"switch.wb": "off"}, WALLBOX, plan=_plan(False), day=_day())
    ctl = EvController(runtime)
    await ctl.async_apply(NOW)
    runtime.hass.states.values["switch.wb"] = "on"  # person starts a charge
    await ctl.async_apply(NOW + timedelta(minutes=5))
    assert ctl.manual_hold_until == DEPARTURE
    runtime.hass.states.values["switch.wb"] = "off"  # and stops it again
    await ctl.async_apply(NOW + timedelta(minutes=10))
    assert ctl.manual_hold_until is None
    # The plan decides again: a cheap slot later turns it on.
    runtime.last_plan = _plan(True)
    await ctl.async_apply(NOW + timedelta(minutes=20))
    assert runtime.hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.wb"})]


def test_a_dashboard_choice_releases_the_hold():
    runtime = _Runtime({"switch.wb": "on"}, WALLBOX, plan=_plan(False), day=_day())
    ctl = EvController(runtime)
    ctl.manual_hold_until = DEPARTURE
    ctl.release_manual_hold()
    assert ctl.manual_hold_until is None and ctl.last_command is None


# ── heating for the departure: 24. 11. 2026 ──────────────────────────────

HEAT = {
    **WALLBOX,
    "ev_climate_entity": "climate.car",
    "ev_climate_when": "always",
    "ev_current_entity": "number.amps",
    "ev_on_backup_circuit": True,
}


def _heat_runtime(mode="Home 1", amps="16", override_until=None):
    states = {
        "switch.wb": "off",
        "climate.car": ("off", {"hvac_modes": ["heat_cool", "off"]}),
        "number.amps": (amps, {"min": 0, "max": 32}),
    }
    runtime = _Runtime(states, HEAT, plan=_plan(False), day=_day())
    runtime.planned_box_mode = lambda: mode
    runtime.box_in_ups = lambda: mode == "Home UPS"
    runtime.request_ups = lambda: None
    if override_until is not None:
        runtime.charge_override = SimpleNamespace(mode="by", until=override_until)
    return runtime


async def test_charged_by_time_is_the_departure_for_heating():
    """"Charged by 05:00" was set; the heating waited for the profile's 07:00."""
    five = DEPARTURE.replace(hour=5)
    runtime = _heat_runtime(override_until=five)
    runtime.next_day = _day(departure=DEPARTURE.replace(hour=7))
    ctl = EvController(runtime)
    await ctl.async_apply(five - timedelta(minutes=19))
    assert ("climate", "set_temperature", {"entity_id": "climate.car", "temperature": 22.0, "hvac_mode": "heat_cool"}) \
        in runtime.hass.services.calls
    assert ctl.preheat_until == five


async def test_heating_keeps_the_wallbox_on_until_departure():
    runtime = _heat_runtime(mode="Home UPS")
    ctl = EvController(runtime)
    await ctl.async_apply(DEPARTURE - timedelta(minutes=19))
    assert ("switch", "turn_on", {"entity_id": "switch.wb"}) in runtime.hass.services.calls
    assert ctl.preheating(DEPARTURE - timedelta(minutes=5))
    # Cheap grid (the plan charges the battery): full current stays.
    assert not ctl.on_home_battery()
    assert not any(c[0] == "number" for c in runtime.hass.services.calls)
    # After the departure the plan decides again.
    runtime.hass.states.values["switch.wb"] = "on"
    await ctl.async_apply(DEPARTURE + timedelta(minutes=1))
    assert ctl.preheat_until is None
    assert runtime.hass.services.calls[-1] == ("switch", "turn_off", {"entity_id": "switch.wb"})


async def test_dear_grid_heats_at_six_amps_from_the_home_battery_and_restores():
    runtime = _heat_runtime(mode="Home 1")
    ctl = EvController(runtime)
    await ctl.async_apply(DEPARTURE - timedelta(minutes=19))
    calls = runtime.hass.services.calls
    assert ("number", "set_value", {"entity_id": "number.amps", "value": 6.0}) in calls
    # Home 1 stays: no wait for Home UPS, the wallbox goes on at once.
    assert ("switch", "turn_on", {"entity_id": "switch.wb"}) in calls
    assert ctl.on_home_battery()
    runtime.hass.states.values["number.amps"] = ("6", {"min": 0, "max": 32})
    runtime.hass.states.values["switch.wb"] = "on"
    await ctl.async_apply(DEPARTURE + timedelta(minutes=1))
    assert not ctl.on_home_battery()
    assert ("number", "set_value", {"entity_id": "number.amps", "value": 16.0}) in runtime.hass.services.calls


# ── the car puts its own limit back when the heating starts: 9. 12. 2026 ──

LIMIT_HEAT = {
    **HEAT,
    "ev_charge_limit_entity": "number.limit",
    "ev_connector_status_entity": "sensor.connector",
    "ev_soc_entity": "sensor.soc",
}


def _limit_heat_runtime():
    runtime = _heat_runtime(mode="Home UPS")
    runtime.options = LIMIT_HEAT
    runtime.hass.states.values.update(
        {
            "number.limit": ("80", {"min": 50, "max": 100, "step": 10}),
            "sensor.connector": "Finishing",
            "sensor.soc": "100",
        }
    )
    runtime.user_target_limit = lambda: 100.0
    runtime.set_car_limit = lambda: True
    return runtime


def _limit_calls(runtime):
    return [c for c in runtime.hass.services.calls if c[0] == "number" and c[2]["entity_id"] == "number.limit"]


async def test_the_limit_is_sent_again_after_the_car_put_its_own_back():
    """9. 12.: 100 % went out with the heating; the car held 80 % and left with 88 %."""
    runtime = _limit_heat_runtime()
    ctl = EvController(runtime)
    start = DEPARTURE - timedelta(minutes=19)
    await ctl.async_apply(start)
    assert _limit_calls(runtime) == [("number", "set_value", {"entity_id": "number.limit", "value": 100.0})]
    # The car integration shows what it sent, the car holds 80 % again.
    runtime.hass.states.values["number.limit"] = ("100", {"min": 50, "max": 100, "step": 10})

    await ctl.async_apply(start + timedelta(seconds=30))
    assert len(_limit_calls(runtime)) == 1  # the car has not put its own back yet

    await ctl.async_apply(start + timedelta(minutes=1))
    assert len(_limit_calls(runtime)) == 2

    await ctl.async_apply(start + timedelta(minutes=2))
    assert len(_limit_calls(runtime)) == 2  # once, not every minute


async def test_a_car_that_stops_drawing_below_the_limit_gets_it_again():
    runtime = _limit_heat_runtime()
    ctl = EvController(runtime)
    start = DEPARTURE - timedelta(minutes=19)
    await ctl.async_apply(start)
    await ctl.async_apply(start + timedelta(minutes=1))
    runtime.hass.states.values["number.limit"] = ("100", {"min": 50, "max": 100, "step": 10})
    runtime.hass.states.values["sensor.connector"] = "SuspendedEV"

    runtime.hass.states.values["sensor.soc"] = "97"  # near full: the car may rest
    await ctl.async_apply(start + timedelta(minutes=12))
    assert len(_limit_calls(runtime)) == 2

    runtime.hass.states.values["sensor.soc"] = "88"
    await ctl.async_apply(start + timedelta(minutes=13))
    assert len(_limit_calls(runtime)) == 3
    await ctl.async_apply(start + timedelta(minutes=15))
    assert len(_limit_calls(runtime)) == 3  # not sooner than the car cloud answers


async def test_no_limit_is_sent_after_the_departure_or_without_the_choice():
    runtime = _limit_heat_runtime()
    ctl = EvController(runtime)
    start = DEPARTURE - timedelta(minutes=19)
    await ctl.async_apply(start)
    runtime.hass.states.values["number.limit"] = ("80", {"min": 50, "max": 100, "step": 10})
    runtime.last_plugged = False  # the car left
    await ctl.async_apply(start + timedelta(minutes=5))
    assert len(_limit_calls(runtime)) == 1

    runtime2 = _limit_heat_runtime()
    runtime2.set_car_limit = lambda: False
    ctl2 = EvController(runtime2)
    await ctl2.async_apply(start)
    await ctl2.async_apply(start + timedelta(minutes=1))
    assert _limit_calls(runtime2) == []


async def test_the_heating_survives_a_restart():
    """An HA restart during the heating: no second start, the limit still follows it."""
    runtime = _limit_heat_runtime()
    start = DEPARTURE - timedelta(minutes=19)
    await EvController(runtime).async_apply(start)
    heat_starts = [c for c in runtime.hass.services.calls if c[0] == "climate"]
    assert len(heat_starts) == 1 and "heating" in runtime.control_state

    restarted = EvController(runtime)  # the store kept control_state
    await restarted.async_apply(start + timedelta(minutes=5))
    assert [c for c in runtime.hass.services.calls if c[0] == "climate"] == heat_starts
    assert restarted.preheat_until == DEPARTURE
    assert len(_limit_calls(runtime)) == 2  # the car may hold its own limit again


async def test_a_heating_record_for_a_past_departure_is_dropped():
    runtime = _limit_heat_runtime()
    runtime.control_state["heating"] = {
        "for": (DEPARTURE - timedelta(days=1)).isoformat(),
        "started": (DEPARTURE - timedelta(days=1, minutes=20)).isoformat(),
        "preheat_until": None,
    }
    ctl = EvController(runtime)
    await ctl.async_apply(DEPARTURE - timedelta(hours=3))
    assert "heating" not in runtime.control_state
    assert ctl.preconditioned_for is None

    runtime.control_state["heating"] = {"for": "garbage"}
    await EvController(runtime).async_apply(DEPARTURE - timedelta(hours=3))
    assert "heating" not in runtime.control_state
