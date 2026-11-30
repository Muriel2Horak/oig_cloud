"""Proxy-only HOLD control for the box battery minimum trigger."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from ...control import proxy_control as pc

_LOGGER = logging.getLogger(__name__)
_STATE_KEY = "_oig_battery_hold"
_BAT_MIN_KEY = "tbl_batt_prms_bat_min"
_BAT_MIN_ENTITY = "tbl_batt_prms_bat_min"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class BatteryHoldController:
    """Persist the operator floor and apply verified proxy ``bat_min`` writes."""

    def __init__(self, hass: Any, entry: Any, box_id: str, *, sensor: Any = None) -> None:
        self.hass = hass
        self.entry = entry
        self.box_id = str(box_id)
        self.sensor = sensor
        stored = (getattr(entry, "data", None) or {}).get(_STATE_KEY, {})
        self.state: dict[str, Any] = dict(stored) if isinstance(stored, dict) else {}

    @property
    def user_floor_pct(self) -> float | None:
        value = self.state.get("user_floor_pct")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def active_target_pct(self) -> float | None:
        value = self.state.get("active_target_pct")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def capabilities_disabled(self) -> bool:
        until = self.state.get("cooldown_until")
        try:
            deadline = datetime.fromisoformat(str(until))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            return deadline > _now()
        except (TypeError, ValueError):
            return False

    def _save(self) -> None:
        data = dict(getattr(self.entry, "data", None) or {})
        data[_STATE_KEY] = dict(self.state)
        manager = getattr(self.hass, "config_entries", None)
        update = getattr(manager, "async_update_entry", None)
        # Test doubles and partially initialized config entries can lack an ID;
        # persist locally without asking Home Assistant to index such an entry.
        if callable(update) and getattr(self.entry, "entry_id", None):
            update(self.entry, data=data)
        try:
            self.entry.data = data
        except (AttributeError, TypeError):
            pass

    def observe_live_floor(self, live_pct: float | None) -> float | None:
        """Capture the live floor, or learn an operator change during HOLD."""
        if live_pct is None or not 0 < float(live_pct) < 100:
            return self.user_floor_pct
        live_pct = float(live_pct)
        target = self.active_target_pct
        if target is None or not math.isclose(live_pct, target, abs_tol=0.01):
            if self.user_floor_pct is None or not math.isclose(
                live_pct, self.user_floor_pct, abs_tol=0.01
            ):
                self.state["user_floor_pct"] = live_pct
                self._save()
        return self.user_floor_pct

    def _read_live(self) -> float | None:
        return pc.read_proxy_number(self.hass, self.box_id, _BAT_MIN_ENTITY)

    def _write_limit(self) -> int:
        try:
            return max(1, int(self._options().get("hold_max_bat_min_writes_per_hour", 4)))
        except (TypeError, ValueError):
            return 4

    def _options(self) -> dict[str, Any]:
        return dict(getattr(self.entry, "options", None) or {})

    async def _write_verified(self, value: float) -> bool:
        if not pc.local_route_available(self.hass, self.entry):
            raise RuntimeError("local proxy control route is unavailable")
        await pc.async_write(self.hass, self.box_id, _BAT_MIN_KEY, value, {})
        try:
            timeout = max(
                0.0,
                float(
                    self._options().get(
                        "hold_readback_timeout_seconds",
                        self._options().get("hold_write_timeout_seconds", 120),
                    )
                ),
            )
        except (TypeError, ValueError):
            timeout = 120.0
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            observed = self._read_live()
            if observed is not None and math.isclose(observed, value, abs_tol=0.01):
                return True
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(min(2.0, max(0.05, deadline - asyncio.get_running_loop().time())))

    def _rate_limited(self) -> bool:
        now = _now()
        recent: list[str] = []
        for raw in self.state.get("writes", []):
            try:
                at = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                continue
            if now - at < timedelta(hours=1):
                recent.append(raw)
        self.state["writes"] = recent
        if len(recent) >= self._write_limit():
            self._save()
            return True
        recent.append(now.isoformat())
        self._save()
        return False

    async def _write_floor_best_effort(self, floor: float) -> bool:
        if not pc.local_route_available(self.hass, self.entry):
            _LOGGER.warning("HOLD floor restore skipped: local proxy route unavailable")
            return False
        try:
            return await self._write_verified(floor)
        except Exception as err:  # preserve the primary failure and keep safety state
            _LOGGER.warning("HOLD floor restore write failed: %s", err)
            return False

    async def _fail_safe(self, floor: float, reason: str) -> bool:
        restored = await self._write_floor_best_effort(floor)
        if restored:
            self.state["active_target_pct"] = None
        try:
            minutes = max(
                0,
                float(
                    self._options().get(
                        "hold_cooldown_minutes",
                        self._options().get("hold_failure_cooldown_minutes", 60),
                    )
                ),
            )
        except (TypeError, ValueError):
            minutes = 60.0
        self.state["cooldown_until"] = (_now() + timedelta(minutes=minutes)).isoformat()
        self._save()
        if self.sensor is not None:
            schedule = getattr(self.sensor, "_schedule_forecast_retry", None)
            if callable(schedule):
                schedule(1.0)
        _LOGGER.warning("HOLD disabled for cooldown after %s; planner replan requested", reason)
        return False

    async def apply_action(self, action: str, current_soc_pct: float | None) -> bool:
        """Apply HOLD target, or release to the remembered operator floor."""
        if not pc.local_route_available(self.hass, self.entry):
            _LOGGER.warning("HOLD skipped because local proxy control is unavailable")
            return False
        live = self._read_live()
        floor = self.observe_live_floor(live)
        if floor is None:
            _LOGGER.warning("HOLD skipped because operator bat_min floor is unavailable")
            return False
        holding = str(action).lower() == "hold"
        if holding and self.capabilities_disabled:
            return False
        target = (
            max(float(floor), min(95, math.ceil(float(current_soc_pct))))
            if holding and current_soc_pct is not None
            else float(floor)
        )
        if holding and current_soc_pct is None:
            return False
        if live is not None and math.isclose(live, target, abs_tol=0.01):
            self.state["active_target_pct"] = target if holding else None
            self._save()
            return True
        if self._rate_limited():
            return await self._fail_safe(float(floor), "bat_min write rate limit")
        try:
            verified = await self._write_verified(target)
        except Exception as err:
            return await self._fail_safe(float(floor), f"bat_min write dropped ({err})")
        if not verified:
            return await self._fail_safe(float(floor), "bat_min readback timeout")
        self.state["active_target_pct"] = target if holding else None
        self._save()
        return True

    async def restore_after_restart(self) -> bool:
        """Restore the saved floor before resuming after an interrupted HOLD."""
        target = self.active_target_pct
        floor = self.user_floor_pct
        if target is None or floor is None:
            return True
        if not pc.local_route_available(self.hass, self.entry):
            _LOGGER.warning("HOLD restart restore deferred because local proxy control is unavailable")
            return False
        try:
            ok = await self._write_verified(floor)
        except Exception as err:
            return await self._fail_safe(floor, f"restart restore failed ({err})")
        if not ok:
            return await self._fail_safe(floor, "restart restore timeout")
        self.state["active_target_pct"] = None
        self._save()
        return True


def controller_for_sensor(sensor: Any) -> BatteryHoldController | None:
    """Return the cached controller for an attached planner sensor."""
    hass = getattr(sensor, "hass", None) or getattr(sensor, "_hass", None)
    entry = getattr(sensor, "_config_entry", None)
    box_id = getattr(sensor, "_box_id", None)
    if hass is None or entry is None or not box_id:
        return None
    controller = getattr(sensor, "_battery_hold_controller", None)
    if controller is None:
        controller = BatteryHoldController(hass, entry, str(box_id), sensor=sensor)
        sensor._battery_hold_controller = controller
    if not getattr(sensor, "_battery_hold_unload_registered", False):
        register_unload = getattr(entry, "async_on_unload", None)
        if callable(register_unload):
            register_unload(controller.restore_after_restart)
            sensor._battery_hold_unload_registered = True
    return controller
