"""Regression tests for executor safety behavior."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.oig_cloud.battery_forecast.planning import auto_switch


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
