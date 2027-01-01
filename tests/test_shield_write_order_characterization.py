"""Exact order of writes, log events and retries in the shield queue.

These tests pin what the queue does step by step, so a refactor of the code
that writes settings into the inverter cannot change the order unnoticed.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError

from custom_components.oig_cloud import services as svc
from custom_components.oig_cloud.control import proxy_control as pc
from custom_components.oig_cloud.shield import core, dispatch, queue, validation

BOX = "2206237016"
NOW = 1_000_000.0
MODE_SERVICE = "oig_cloud.set_box_mode"
MODE_WRITE = (BOX, pc.PARAM_BOX_MODE, "Home 2", "tbl_box_prms", "MODE", "1", NOW - 10)
GRID_WRITE = (BOX, pc.PARAM_TO_GRID, True, "tbl_invertor_prms", "TO_GRID", "1", NOW - 5)


class TraceShield:
    """Records every awaited or scheduled side effect in one list."""

    def __init__(self, trace, results=()):
        self.trace = trace
        self.proxy_results = list(results)
        self.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None))

    def record_proxy_result(self, state):
        self.trace.append(("record", state))

    def _normalize_value(self, value):
        return validation.normalize_value(value)

    async def _log_event(self, event, service, data, reason=None, context=None):
        self.trace.append(("event", event, reason, sorted(data)))

    async def _log_telemetry(self, event, service, data):
        self.trace.append(("telemetry", event, sorted(data)))


@pytest.fixture
def trace(monkeypatch):
    calls: list = []

    async def _write(_hass, box_id, key, value, params):
        calls.append(("write", box_id, key, value, params.get(pc.RESENT_KEY)))
        if key == pc.PARAM_BOX_MODE:
            raise HomeAssistantError("entity unavailable")

    async def _decision(_shield, **kwargs):
        calls.append(("decision", kwargs["event_name"], kwargs["detail_result_reason"]))

    monkeypatch.setattr(queue, "async_write", _write)
    monkeypatch.setattr(queue, "emit_shield_decision_event", _decision)
    monkeypatch.setattr(
        queue, "schedule_acceptance_check", lambda _shield, *delay: calls.append(("schedule", *delay))
    )
    monkeypatch.setattr(queue.time, "time", lambda: NOW)
    return calls


def _result(write, result, event_id):
    return {
        "event_id": event_id, "result": result, "table": write[3], "key": write[4],
        "value": write[5], "source": "local", "reason": "", "at": write[6] + 1,
    }


def _info(*writes, **params):
    return {
        "called_at": datetime.now(),
        "entities": {"sensor.x": "Home 2"},
        "original_states": {},
        "params": {pc.WRITES_KEY: tuple(writes), pc.ROUTE_KEY: pc.ROUTE_LOCAL, **params},
        "call": (None, "oig_cloud", "set_box_mode", False, None),
    }


LOGGED = ["entities", "original_states", "params"]


@pytest.mark.asyncio
async def test_acknowledged_write_completes_then_releases(trace):
    shield = TraceShield(trace, [_result(MODE_WRITE, "ack", "a")])
    assert await queue._process_pending_service(shield, MODE_SERVICE, _info(MODE_WRITE)) is True
    assert trace == [
        ("record", None),
        ("event", "completed", "Box potvrdil přijetí nastavení", LOGGED),
        ("event", "released", "Semafor uvolněn – box nastavení přijal", ["entities", "params"]),
    ]


@pytest.mark.asyncio
async def test_acknowledged_mode_before_a_charge_current_keeps_waiting(trace):
    shield = TraceShield(trace, [_result(MODE_WRITE, "ack", "a")])
    info = _info(MODE_WRITE, _await_readback=True)
    assert await queue._process_pending_service(shield, MODE_SERVICE, info) is False
    assert trace == [("record", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age", "resent"), [(queue.PROXY_ACCEPT_WINDOW_S - 0.5, False), (queue.PROXY_ACCEPT_WINDOW_S, True)]
)
async def test_missing_result_is_resent_only_after_the_window(trace, age, resent):
    write = (*GRID_WRITE[:6], NOW - age)
    info = _info(write)
    assert await queue._process_pending_service(TraceShield(trace), MODE_SERVICE, info) is False
    assert bool(info["params"].get(pc.RESENT_KEY)) is resent
    assert [c[0] for c in trace] == (["record", "event", "write", "schedule"] if resent else ["record"])


@pytest.mark.asyncio
async def test_failed_writes_are_resent_once_in_order_even_when_one_raises(trace):
    shield = TraceShield(
        trace, [_result(MODE_WRITE, "timeout", "m"), _result(GRID_WRITE, "dropped", "g")]
    )
    info = _info(MODE_WRITE, GRID_WRITE, **{pc.USED_RESULTS_KEY: ("old",)})
    assert await queue._process_pending_service(shield, MODE_SERVICE, info) is False
    assert trace == [
        ("record", None),
        ("event", "change_requested", "Box nastavení nepřijal – posílám znovu přes proxy",
         ["entities", "params"]),
        ("write", BOX, pc.PARAM_BOX_MODE, "Home 2", True),
        ("write", BOX, pc.PARAM_TO_GRID, True, True),
        ("schedule",),
    ]
    assert info["params"][pc.USED_RESULTS_KEY] == ("old", "m", "g")


@pytest.mark.asyncio
async def test_only_the_failed_write_is_resent_while_another_waits(trace):
    shield = TraceShield(trace, [_result(GRID_WRITE, "timeout", "g")])
    assert await queue._process_pending_service(shield, MODE_SERVICE, _info(MODE_WRITE, GRID_WRITE)) is False
    assert [c[2] for c in trace if c[0] == "write"] == [pc.PARAM_TO_GRID]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "retried", "reason"),
    [
        ({}, True, "Box nastavení přes proxy nepřijal – zkusím cloud"),
        ({"_box_mode_step": "charge"}, False, "Box nastavení nepřijal (jde jen přes proxy)"),
    ],
)
async def test_second_failure_ends_the_step(trace, params, retried, reason):
    shield = TraceShield(trace, [_result(GRID_WRITE, "timeout", "g")])
    info = _info(GRID_WRITE, **{pc.RESENT_KEY: True, **params})
    assert await queue._process_pending_service(shield, MODE_SERVICE, info) is True
    assert trace == [("record", None), ("event", "timeout", reason, LOGGED)]
    assert getattr(shield, "cloud_retries", None) == ([(MODE_SERVICE, info)] if retried else None)


@pytest.mark.asyncio
async def test_shield_timeout_logs_queues_the_cloud_retry_then_reports(trace):
    shield = TraceShield(trace)
    shield.cloud_retries = [("earlier", {})]
    info = _info(GRID_WRITE)
    info["called_at"] = datetime.now() - timedelta(minutes=queue.TIMEOUT_MINUTES + 1)
    stopped = []
    queue._APPLIED_WATCHERS[id(info["params"])] = lambda: stopped.append(True)
    assert await queue._process_pending_service(shield, MODE_SERVICE, info) is True
    assert stopped == [True]
    assert trace == [
        ("event", "timeout", None, LOGGED),
        ("decision", "shield_call_timeout", "timeout_exceeded"),
    ]
    assert shield.cloud_retries == [("earlier", {}), (MODE_SERVICE, info)]


@pytest.mark.asyncio
async def test_formating_mode_timeout_counts_as_completed(trace):
    shield = TraceShield(trace)
    info = _info()
    info["called_at"] = datetime.now() - timedelta(minutes=3)
    assert await queue._process_pending_service(shield, "oig_cloud.set_formating_mode", info) is True
    assert trace == [
        ("event", "completed", "Formátování dokončeno (automaticky po 2 min)", LOGGED),
        ("telemetry", "completed", ["entities", "params", "reason"]),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [True, False])
async def test_matching_readback_finishes_only_an_applied_mode(trace, monkeypatch, applied):
    monkeypatch.setattr(queue, "_entities_match", lambda *_a: True)
    monkeypatch.setattr(queue, "_mode_applied", lambda *_a: applied)
    # The failed result must not matter: the readback already shows the target.
    shield = TraceShield(trace, [_result(GRID_WRITE, "timeout", "g")])
    assert await queue._process_pending_service(shield, MODE_SERVICE, _info(GRID_WRITE)) is applied
    assert [c[:2] for c in trace] == (
        [("event", "completed"), ("telemetry", "completed"), ("event", "released")] if applied else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"mode": "home_2"}])
async def test_cloud_write_without_readback_just_waits(trace, params):
    info = {**_info(), "params": params}
    assert await queue._process_pending_service(TraceShield(trace), MODE_SERVICE, info) is False
    assert trace == []


@pytest.mark.parametrize(
    ("entity_id", "expected", "current", "pair"),
    [
        ("sensor.x_invertor_prm1_p_max_feed_grid", "4000", "3999.6", ("4000", "4000")),
        ("sensor.x_invertor_prm1_p_max_feed_grid", "4000", "nan", ("4000", "nan")),
        ("sensor.x_invertor_prm1_p_max_feed_grid", 4000, None, ("4000", "")),
        ("sensor.x_invertor_prm1_p_max_feed_grid", "4000", "abc", ("4000", "abc")),
        ("number.x", "121", "121.0", ("121.0", "121.0")),
        ("number.x", "0.1234", "0.1236", ("0.123", "0.124")),
        ("binary_sensor.x_invertor_prms_to_grid", "Omezeno", "on", ("zapnuto", "zapnuto")),
        ("sensor.x_invertor_prms_to_grid", "Omezeno", "on", ("omezeno", "zapnuto")),
        ("sensor.x", "Home 1", "unavailable", ("home1", "unavailable")),
    ],
)
def test_values_are_normalized_for_comparison(entity_id, expected, current, pair):
    assert queue._normalize_entity_values(TraceShield([]), entity_id, expected, current) == pair


def _box_mode_shield(states):
    return SimpleNamespace(
        hass=SimpleNamespace(
            states=SimpleNamespace(
                get=lambda entity_id: SimpleNamespace(state=states[entity_id]) if entity_id in states else None
            )
        ),
        last_checked_entity_id=None,
    )


@pytest.mark.parametrize(
    ("data", "app_state", "outcome"),
    [
        ({"home_grid_v": True}, "0", {"sensor._box_prm2_app": 1}),
        ({"home_grid_v": True}, "1.0", {}),
        ({"home_grid_v": None, "home_grid_vi": None}, "4", {}),
        ({"home_grid_v": None}, "0", {}),
        ({"mode": "None", "home_grid_vi": True}, "1", {"sensor._box_prm2_app": 3}),
        ({"mode": "home_1", "home_grid_vi": True, "_box_mode_step": "app"}, "0", {"sensor._box_prm2_app": 2}),
        ({"home_grid_v": True}, "unknown", "box_prm2_app sensor is unknown"),
        ({"home_grid_v": True}, None, "box_prm2_app sensor is unavailable"),
        ({"home_grid_v": True}, "abc", "box_prm2_app sensor has invalid state 'abc'"),
        ({"mode": "home_1", "_box_mode_step": "app"}, "0", "App step requires"),
        ({}, "0", {}),
    ],
)
def test_expected_toggle_state(data, app_state, outcome):
    shield = _box_mode_shield({} if app_state is None else {"sensor._box_prm2_app": app_state})
    if isinstance(outcome, dict):
        assert validation._expected_box_mode(shield, data, lambda suffix: f"sensor.{suffix}") == outcome
        return
    with pytest.raises(vol.Invalid, match=outcome):
        validation._expected_box_mode(shield, data, lambda suffix: f"sensor.{suffix}")


@pytest.mark.parametrize(
    ("data", "current", "outcome"),
    [
        ({"mode": "home_ups"}, "Home 1", {"sensor._box_prms_mode": "Home UPS"}),
        ({"mode": "3", "_box_mode_step": "mode"}, "Home UPS", {}),
        ({"mode": "home_7"}, None, {"sensor._box_prms_mode": "home_7"}),
        # The mode wins when a call was not split.
        ({"mode": "home_1", "home_grid_v": True}, "Home 2", {"sensor._box_prms_mode": "Home 1"}),
        ({"mode": "home_1", "charge_current": 50}, "Home 2", {"sensor._box_prms_mode": "Home 1"}),
    ],
)
def test_expected_main_mode(data, current, outcome):
    shield = _box_mode_shield({} if current is None else {"sensor._box_prms_mode": current})
    assert validation._expected_box_mode(shield, data, lambda suffix: f"sensor.{suffix}") == outcome
    assert shield.last_checked_entity_id == "sensor._box_prms_mode"
    assert validation._expected_box_mode(shield, data, lambda _suffix: None) == {}


def test_mode_toggles_and_current_split_into_three_ordered_steps():
    params = {"mode": "home_ups", "home_grid_v": True, "charge_current": 50, "acknowledgement": True}
    steps = dispatch._split_box_mode_params(params)
    # Key order matters too: the queue metadata is keyed by str(params).
    assert [str(step) for step in steps] == [
        "{'mode': 'home_ups', 'acknowledgement': True, '_box_mode_step': 'mode', '_await_readback': True}",
        "{'home_grid_v': True, 'acknowledgement': True, '_box_mode_step': 'app'}",
        "{'charge_current': 50, 'acknowledgement': True, '_box_mode_step': 'charge'}",
    ]
    assert dispatch._split_box_mode_params({"mode": "home_1", "charge_current": None}) is None
    assert dispatch._split_box_mode_params({"charge_current": 50}) is None


def test_listener_watches_the_proxy_result_once_for_proxy_writes():
    shield = SimpleNamespace(
        pending={
            "a": {"entities": {"sensor.a": 1}, "params": {pc.WRITES_KEY: (MODE_WRITE,)},
                  "power_monitor": {"entity_id": "sensor.p"}},
            "b": {"entities": {"sensor.b": 1}, "params": {pc.WRITES_KEY: (GRID_WRITE,)}},
            "c": {"entities": {"sensor.c": 1}, "params": None},
        }
    )
    assert core.ServiceShield._collect_pending_entity_ids(shield) == [
        "sensor.a", "sensor.p", pc.PROXY_RESULT_ENTITY_ID, "sensor.b", "sensor.c",
    ]


@pytest.fixture
def grid_writes(monkeypatch):
    calls: list = []

    async def _local(_hass, _box, key, value, data):
        calls.append(("proxy", key, value, data[pc.ROUTE_KEY]))

    async def _cloud_mode(value):
        calls.append(("cloud_mode", value))

    async def _cloud_limit(value):
        calls.append(("cloud_limit", value))
        return False

    monkeypatch.setattr(
        svc, "_get_entry_client",
        lambda *_a: SimpleNamespace(set_grid_delivery=_cloud_mode, set_grid_delivery_limit=_cloud_limit),
    )
    monkeypatch.setattr(svc, "_resolve_box_id_from_service", lambda *_a: BOX)
    monkeypatch.setattr(svc, "_validate_grid_delivery_inputs", lambda *_a: None)
    monkeypatch.setattr(svc.pc, "async_write", _local)
    monkeypatch.setattr(svc.pc, "use_local_route", lambda _h, _e, _b, data: not data.get(pc.FORCE_CLOUD_KEY))
    return calls


@pytest.mark.asyncio
async def test_grid_delivery_writes_mode_then_limit_on_one_route(grid_writes):
    data = {"mode": "limited", "limit": 4000}
    await svc._action_set_grid_delivery(None, None, data, "", True)
    assert grid_writes == [
        ("proxy", pc.PARAM_TO_GRID, True, pc.ROUTE_LOCAL),
        ("proxy", pc.PARAM_EXPORT_LIMIT, 4000, pc.ROUTE_LOCAL),
    ]
    grid_writes.clear()
    data = {"mode": "off", "limit": 4000, pc.FORCE_CLOUD_KEY: True}
    with pytest.raises(vol.Invalid, match="Limit se nepodařilo nastavit"):
        await svc._action_set_grid_delivery(None, None, data, "", True)
    await svc._action_set_grid_delivery(None, None, data, "", False)
    assert grid_writes == [("cloud_mode", 0), ("cloud_limit", 4000)] * 2
    assert data[pc.ROUTE_KEY] == pc.ROUTE_CLOUD


@pytest.mark.asyncio
async def test_unknown_grid_mode_is_refused_before_any_write(grid_writes):
    for forced in (True, False):
        with pytest.raises(vol.Invalid, match="Neplatný režim přetoků"):
            await svc._action_set_grid_delivery(
                None, None, {"mode": "nope", "limit": 1, pc.FORCE_CLOUD_KEY: forced}, "", True
            )
    assert grid_writes == []


@pytest.mark.parametrize(
    ("data", "valid"),
    [
        ({}, False),
        ({"mode": None, "home_grid_v": None}, False),
        ({"home_grid_vi": False}, True),
        ({"charge_current": 50}, True),
        ({"charge_current": 50, "mode": "home_ups"}, True),
        ({"charge_current": 50, "mode": "home_1"}, False),
        ({"mode": "home_1"}, True),
    ],
)
def test_box_mode_payload_needs_something_to_set(data, valid):
    if valid:
        assert svc._validate_box_mode_payload(data) is data
        return
    with pytest.raises(vol.Invalid):
        svc._validate_box_mode_payload(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("shielded", [True, False])
async def test_precheck_runs_before_the_write_and_may_change_the_data(monkeypatch, shielded):
    calls: list = []
    registered: dict = {}

    async def _precheck(_hass, _entry, data):
        calls.append(("precheck", dict(data)))
        data["added"] = True

    async def _action(_hass, _entry, data):
        calls.append(("action", dict(data)))

    async def _intercept(_domain, service, data, _handler, blocking, context):
        calls.append(("action", dict(data["params"])))

    monkeypatch.setattr(svc, "SERVICE_PRECHECKS", {"checked": _precheck})
    monkeypatch.setattr(
        svc, "_entry_service_actions", lambda shielded: [("checked", _action, None), ("plain", _action, None)]
    )
    monkeypatch.setattr(svc, "_register_boiler_services", lambda *_a: None)
    hass = SimpleNamespace(
        services=SimpleNamespace(
            has_service=lambda *_a: False,
            async_register=lambda _domain, name, handler, **_kw: registered.__setitem__(name, handler),
        )
    )
    entry = SimpleNamespace(entry_id="entry")
    if shielded:
        await svc.async_setup_entry_services_with_shield(
            hass, entry, SimpleNamespace(intercept_service_call=_intercept)
        )
    else:
        await svc.async_setup_entry_services_fallback(hass, entry)
    call = SimpleNamespace(data={"a": 1}, context=None)
    await registered["checked"](call)
    await registered["plain"](call)
    assert calls == [
        ("precheck", {"a": 1}), ("action", {"a": 1, "added": True}), ("action", {"a": 1}),
    ]
    assert call.data == {"a": 1}
