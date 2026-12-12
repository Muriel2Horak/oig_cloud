"""Regression tests for executor safety behavior."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.oig_cloud.battery_forecast.planning import auto_switch
from custom_components.oig_cloud.battery_forecast.planning.battery_hold import (
    BatteryHoldController,
)


@pytest.mark.asyncio
async def test_ups_watchdog_reapplies_configured_current_after_fmt(monkeypatch):
    """A transient 6 A box cap must not stick for the whole UPS stretch."""
    import custom_components.oig_cloud.control.proxy_control as pc

    now = datetime(2026, 11, 29, 12, 5, tzinfo=timezone.utc)
    calls = []

    async def call(_domain, _service, data, blocking=False):
        calls.append(data["charge_current"])

    sensor = SimpleNamespace(
        _hass=SimpleNamespace(
            states=SimpleNamespace(get=lambda _entity: None),
            services=SimpleNamespace(async_call=call),
            data={},
        ),
        _config_entry=SimpleNamespace(options={}),
        _box_id="123",
        _ups_charge_sent_for=(now - timedelta(minutes=3), False),
    )
    since = now - timedelta(minutes=3)
    monkeypatch.setattr(auto_switch, "_get_last_mode_change_time", lambda _s: since)
    limits = iter((6, 125))
    monkeypatch.setattr(pc, "ups_charge_current", lambda *_args: next(limits))
    monkeypatch.setattr(pc, "read_proxy_number", lambda *_args: 50)

    assert await auto_switch.ensure_ups_charge_current(sensor, now) is True
    assert calls == [6]
    # Same UPS stretch; transient box limit has recovered.
    assert await auto_switch.ensure_ups_charge_current(sensor, now + timedelta(seconds=30)) is True
    assert calls == [6, 125]


@pytest.mark.asyncio
async def test_hold_writes_ceil_soc_and_release_restores_configured_floor(monkeypatch):
    from custom_components.oig_cloud.battery_forecast.planning import battery_hold

    writes = []
    state = {"live": 21.0}
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=lambda *a, **k: None))
    entry = SimpleNamespace(data={}, options={"hold_readback_timeout_seconds": 0})
    controller = BatteryHoldController(hass, entry, "123")

    async def write(_hass, _box, key, value, _service_data=None):
        writes.append((key, value))
        state["live"] = float(value)

    monkeypatch.setattr(battery_hold.pc, "async_write", write)
    monkeypatch.setattr(battery_hold.pc, "local_route_available", lambda *_a: True)
    monkeypatch.setattr(
        battery_hold.pc,
        "read_proxy_number",
        lambda *_args, **_kwargs: state["live"],
    )

    assert await controller.apply_action("hold", current_soc_pct=37.2) is True
    assert writes == [("tbl_batt_prms_bat_min", 38)]
    assert await controller.apply_action("discharge", current_soc_pct=37.2) is True
    # The 21 % the box showed before is not the floor; the configured 20 % is.
    assert writes[-1] == ("tbl_batt_prms_bat_min", 20.0)


@pytest.mark.asyncio
async def test_unverified_hold_write_restores_floor_and_enters_cooldown(monkeypatch):
    from custom_components.oig_cloud.battery_forecast.planning import battery_hold

    writes = []
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=lambda *a, **k: None))
    entry = SimpleNamespace(data={}, options={"hold_readback_timeout_seconds": 0, "hold_cooldown_minutes": 60})
    controller = BatteryHoldController(hass, entry, "123")

    async def write(_hass, _box, key, value, _service_data=None):
        writes.append((key, value))

    monkeypatch.setattr(battery_hold.pc, "async_write", write)
    monkeypatch.setattr(battery_hold.pc, "local_route_available", lambda *_a: True)
    monkeypatch.setattr(battery_hold.pc, "read_proxy_number", lambda *_a, **_k: 21.0)

    assert await controller.apply_action("hold", current_soc_pct=37) is False
    assert writes == [("tbl_batt_prms_bat_min", 37), ("tbl_batt_prms_bat_min", 20.0)]
    assert controller.active_target_pct is None
    assert controller.capabilities_disabled is True


@pytest.mark.parametrize(
    ("fraction", "floor"),
    [(None, 20.0), (0.25, 25.0), (0.10, 20.0), (0.99, 95.0), ("x", 20.0)],
)
def test_floor_is_the_configured_minimum_within_what_the_box_accepts(fraction, floor):
    options = {} if fraction is None else {"hw_min_fraction": fraction}
    controller = BatteryHoldController(
        SimpleNamespace(), SimpleNamespace(data={}, options=options), "123"
    )

    assert controller.floor_pct == floor


def test_a_floor_learned_by_older_builds_is_dropped():
    entry = SimpleNamespace(
        data={"_oig_battery_hold": {"user_floor_pct": 89, "active_target_pct": 38}},
        options={},
    )
    controller = BatteryHoldController(SimpleNamespace(), entry, "123")

    assert "user_floor_pct" not in controller.state
    assert controller.floor_pct == 20.0
    assert controller.active_target_pct == 38


@pytest.mark.asyncio
async def test_restart_restores_active_hold_to_configured_floor(monkeypatch):
    from custom_components.oig_cloud.battery_forecast.planning import battery_hold

    writes = []
    state = {"live": 38.0}
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=lambda *a, **k: None))
    entry = SimpleNamespace(
        data={"_oig_battery_hold": {"user_floor_pct": 21, "active_target_pct": 38}},
        options={"hold_readback_timeout_seconds": 0},
    )
    controller = BatteryHoldController(hass, entry, "123")

    async def write(_hass, _box, key, value, _service_data=None):
        writes.append((key, value))
        state["live"] = float(value)

    monkeypatch.setattr(battery_hold.pc, "async_write", write)
    monkeypatch.setattr(battery_hold.pc, "local_route_available", lambda *_a: True)
    monkeypatch.setattr(
        battery_hold.pc,
        "read_proxy_number",
        lambda *_args, **_kwargs: state["live"],
    )

    assert await controller.restore_after_restart() is True
    assert writes == [("tbl_batt_prms_bat_min", 20.0)]
    assert controller.active_target_pct is None


class _RecordingStore:
    """Home Assistant Store stand-in that counts scheduled saves."""

    def __init__(self, loaded=None):
        self.loaded = loaded
        self.saves = 0

    async def async_load(self):
        return self.loaded

    def async_delay_save(self, data_func, _delay):
        self.saves += 1
        self.last = data_func()


@pytest.mark.asyncio
async def test_unchanged_release_does_not_save_state_every_tick(monkeypatch):
    """The watchdog asks every 30 s; an already released box must not be rewritten."""
    from custom_components.oig_cloud.battery_forecast.planning import battery_hold

    store = _RecordingStore()
    controller = BatteryHoldController(
        SimpleNamespace(), SimpleNamespace(data={}, options={}), "123", store=store
    )
    monkeypatch.setattr(battery_hold.pc, "local_route_available", lambda *_a: True)
    monkeypatch.setattr(battery_hold.pc, "read_proxy_number", lambda *_a, **_k: 20.0)

    for _ in range(5):
        assert await controller.apply_action("discharge", current_soc_pct=60) is True
    assert store.saves == 0


@pytest.mark.asyncio
async def test_restart_recovery_runs_once(monkeypatch):
    """Recovery after a restart must not release a HOLD set later in the same run."""
    from custom_components.oig_cloud.battery_forecast.planning import battery_hold

    writes = []
    state = {"live": 38.0}
    store = _RecordingStore({"user_floor_pct": 21, "active_target_pct": 38})
    controller = BatteryHoldController(
        SimpleNamespace(),
        SimpleNamespace(data={}, options={"hold_readback_timeout_seconds": 0}),
        "123",
        store=store,
    )

    async def write(_hass, _box, key, value, _service_data=None):
        writes.append(value)
        state["live"] = float(value)

    monkeypatch.setattr(battery_hold.pc, "async_write", write)
    monkeypatch.setattr(battery_hold.pc, "local_route_available", lambda *_a: True)
    monkeypatch.setattr(battery_hold.pc, "read_proxy_number", lambda *_a, **_k: state["live"])

    assert await controller.async_recover_once() is True
    assert writes == [20.0]
    assert await controller.apply_action("hold", current_soc_pct=55.2) is True
    assert writes == [20.0, 56]
    assert await controller.async_recover_once() is True
    assert writes == [20.0, 56], "a later recovery call must not release the new HOLD"
    assert controller.active_target_pct == 56


def _hold_controller(monkeypatch, live, writes, *, release=None, options=None):
    from custom_components.oig_cloud.battery_forecast.planning import battery_hold

    hass = SimpleNamespace()
    entry = SimpleNamespace(data={}, options={"hold_readback_timeout_seconds": 5, **(options or {})})
    controller = BatteryHoldController(hass, entry, "123", store=_RecordingStore())

    async def write(_hass, _box, key, value, _service_data=None):
        writes.append(value)
        if release is not None:
            await release.wait()
        live["value"] = float(value)

    monkeypatch.setattr(battery_hold.pc, "async_write", write)
    monkeypatch.setattr(battery_hold.pc, "local_route_available", lambda *_a: True)
    monkeypatch.setattr(battery_hold.pc, "read_proxy_number", lambda *_a, **_k: live["value"])
    return controller


@pytest.mark.asyncio
async def test_ticks_during_an_unverified_write_do_not_write_again(monkeypatch):
    """1. 12. 2026: four writes in one minute spent the hourly limit."""
    import asyncio

    writes, live, release = [], {"value": 20.0}, asyncio.Event()
    controller = _hold_controller(monkeypatch, live, writes, release=release)

    first = asyncio.create_task(controller.apply_action("hold", current_soc_pct=31))
    await asyncio.sleep(0)
    assert await controller.apply_action("hold", current_soc_pct=30) is False
    assert await controller.apply_action("hold", current_soc_pct=30) is False
    release.set()

    assert await first is True
    assert writes == [31]
    assert controller.active_target_pct == 31
    assert controller.capabilities_disabled is False


@pytest.mark.asyncio
async def test_a_hold_in_place_keeps_its_target_while_soc_falls(monkeypatch):
    writes, live = [], {"value": 20.0}
    controller = _hold_controller(monkeypatch, live, writes)

    assert await controller.apply_action("hold", current_soc_pct=31) is True
    assert await controller.apply_action("hold", current_soc_pct=30) is True
    assert await controller.apply_action("hold", current_soc_pct=29.4) is True

    assert writes == [31]
    assert controller.active_target_pct == 31


@pytest.mark.asyncio
async def test_the_value_being_written_never_becomes_the_floor(monkeypatch):
    import asyncio

    writes, live, release = [], {"value": 20.0}, asyncio.Event()
    controller = _hold_controller(monkeypatch, live, writes, release=release)

    task = asyncio.create_task(controller.apply_action("hold", current_soc_pct=31))
    await asyncio.sleep(0)
    release.set()
    assert await task is True
    assert controller.floor_pct == 20.0
    assert await controller.apply_action("discharge", current_soc_pct=31) is True
    assert writes == [31, 20.0]


@pytest.mark.asyncio
async def test_a_hold_a_restart_cut_short_is_released_after_start(monkeypatch):
    """6. 12. 2026: a restart cut a write of 89 % short; the store never knew it."""
    writes, live = [], {"value": 89.0}
    controller = _hold_controller(
        monkeypatch, live, writes, options={"battery_hold_planning": True}
    )

    assert await controller.async_recover_once() is True
    assert writes == [20.0]
    assert live["value"] == 20.0


@pytest.mark.asyncio
async def test_without_actions_a_restart_leaves_the_box_value_alone(monkeypatch):
    writes, live = [], {"value": 35.0}
    controller = _hold_controller(monkeypatch, live, writes)

    assert await controller.async_recover_once() is True
    assert writes == []


@pytest.mark.asyncio
async def test_a_release_puts_a_left_behind_bat_min_back_to_the_floor(monkeypatch):
    writes, live = [], {"value": 89.0}
    controller = _hold_controller(monkeypatch, live, writes)

    assert await controller.apply_action("discharge", current_soc_pct=93) is True
    assert writes == [20.0]
    assert controller.active_target_pct is None


@pytest.mark.asyncio
async def test_a_lagging_readback_in_cooldown_writes_nothing_more(monkeypatch):
    """The fail-safe wrote the floor once; a stale readback must not repeat it."""
    writes, live = [], {"value": 89.0}
    controller = _hold_controller(monkeypatch, live, writes)
    controller.state["cooldown_until"] = (
        datetime.now(timezone.utc) + timedelta(minutes=30)
    ).isoformat()

    for _ in range(3):
        assert await controller.apply_action("discharge", current_soc_pct=93) is False
    assert writes == []
