"""Proxy-only HOLD control for the box battery minimum trigger.

HOLD keeps the battery where it is: Home 1 with the box's "Baterie grid minimum"
(bat_min) raised to the current SoC, so the grid covers the house. Measured on
box 2206237016 (29. 11. 2026): a lowered bat_min releases full discharge within
2-2.5 minutes, a write is read back in 35-70 s, the cloud cannot write bat_min.

The executor remembers the operator's own bat_min (the user floor) and always
returns to it. Its state lives in its own store, saved only when it changes:
the config entry would rewrite core.config_entries and run the update listener
on every write.

One write at a time: the auto-switch ticks every 30 s and a readback takes up
to two minutes, so overlapping ticks once spent the hourly write limit on
targets chasing a falling SoC (1. 12. 2026). A HOLD in place keeps its target.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ...control import proxy_control as pc

_LOGGER = logging.getLogger(__name__)
# Earlier builds kept the state in the config entry; still read it once.
_LEGACY_ENTRY_KEY = "_oig_battery_hold"
_BAT_MIN_KEY = "tbl_batt_prms_bat_min"
_STORE_VERSION = 1
_STORE_SAVE_DELAY_S = 2.0
# Highest HOLD target: the box keeps bat_min at least 5 points below "Dobití AC"
# (kept at 100 %), and lowers bat_min by itself otherwise.
_MAX_HOLD_TARGET_PCT = 95
# Readback wait when the option is unset: writes were read back in 35-70 s.
_DEFAULT_READBACK_TIMEOUT_S = 120.0
_DEFAULT_COOLDOWN_MIN = 60.0
_DEFAULT_WRITES_PER_HOUR = 4
_READBACK_POLL_S = 2.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _make_store(hass: Any, box_id: str) -> Any:
    try:
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers.storage import Store
    except ImportError:  # pragma: no cover - always present inside Home Assistant
        return None
    if not isinstance(hass, HomeAssistant):
        return None
    return Store(hass, _STORE_VERSION, f"oig_cloud.battery_hold_{box_id}")


class BatteryHoldController:
    """Remember the operator floor and apply verified proxy ``bat_min`` writes."""

    def __init__(
        self, hass: Any, entry: Any, box_id: str, *, sensor: Any = None, store: Any = None
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.box_id = str(box_id)
        self.sensor = sensor
        self._store = store if store is not None else _make_store(hass, self.box_id)
        self._loaded = self._store is None
        legacy = (getattr(entry, "data", None) or {}).get(_LEGACY_ENTRY_KEY, {})
        self.state: dict[str, Any] = dict(legacy) if isinstance(legacy, dict) else {}
        self.recovered = False
        self._write_lock = asyncio.Lock()
        # Value being written now; never mistaken for the operator floor.
        self._pending_target: Optional[float] = None

    # -- state -------------------------------------------------------------

    @property
    def user_floor_pct(self) -> Optional[float]:
        return _as_float(self.state.get("user_floor_pct"))

    @property
    def active_target_pct(self) -> Optional[float]:
        return _as_float(self.state.get("active_target_pct"))

    @property
    def holding(self) -> bool:
        return self.active_target_pct is not None

    @property
    def capabilities_disabled(self) -> bool:
        try:
            deadline = datetime.fromisoformat(str(self.state.get("cooldown_until")))
        except (TypeError, ValueError):
            return False
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return deadline > _now()

    async def async_load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self.state.update(stored)

    def _set(self, key: str, value: Any) -> None:
        if self.state.get(key) == value:
            return
        self.state[key] = value
        if self._store is not None:
            self._store.async_delay_save(lambda: dict(self.state), _STORE_SAVE_DELAY_S)

    def _option(self, key: str, default: float) -> float:
        value = _as_float((getattr(self.entry, "options", None) or {}).get(key))
        return default if value is None or value < 0 else value

    # -- floor -------------------------------------------------------------

    def observe_live_floor(self, live_pct: Optional[float]) -> Optional[float]:
        """Learn the operator floor: any live value that is not our HOLD target."""
        if live_pct is None or not 0 < float(live_pct) < 100:
            return self.user_floor_pct
        live_pct = float(live_pct)
        ours = [t for t in (self.active_target_pct, self._pending_target) if t is not None]
        if not any(math.isclose(live_pct, t, abs_tol=0.01) for t in ours):
            self._set("user_floor_pct", live_pct)
        return self.user_floor_pct

    def _read_live(self) -> Optional[float]:
        return pc.read_proxy_number(self.hass, self.box_id, _BAT_MIN_KEY)

    def _target_for(self, action: str, floor: float, soc_pct: Optional[float]) -> Optional[float]:
        if str(action).lower() != "hold":
            return float(floor)
        held = self.active_target_pct
        target = held if held is not None else self._entry_target(soc_pct)
        return None if target is None else max(float(floor), target)

    def _entry_target(self, soc_pct: Optional[float]) -> Optional[float]:
        """Target for entering a HOLD; a HOLD in place keeps its own."""
        if soc_pct is None or self.capabilities_disabled:
            return None
        return float(min(_MAX_HOLD_TARGET_PCT, math.ceil(float(soc_pct))))

    # -- writes ------------------------------------------------------------

    async def _write_verified(self, value: float) -> bool:
        if not pc.local_route_available(self.hass, self.entry):
            raise RuntimeError("local proxy control route is unavailable")
        self._pending_target = float(value)
        try:
            return await self._await_readback(value)
        finally:
            self._pending_target = None

    async def _await_readback(self, value: float) -> bool:
        await pc.async_write(self.hass, self.box_id, _BAT_MIN_KEY, value, {})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._option(
            "hold_readback_timeout_seconds", _DEFAULT_READBACK_TIMEOUT_S
        )
        while True:
            observed = self._read_live()
            if observed is not None and math.isclose(observed, value, abs_tol=0.01):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(_READBACK_POLL_S, remaining))

    def _take_write_slot(self) -> bool:
        """Record a write unless the hourly limit is used up."""
        now = _now()
        recent = []
        for raw in self.state.get("writes", []):
            try:
                at = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                continue
            if now - at < timedelta(hours=1):
                recent.append(raw)
        limit = max(1, int(self._option("hold_max_bat_min_writes_per_hour", _DEFAULT_WRITES_PER_HOUR)))
        if len(recent) >= limit:
            self._set("writes", recent)
            return False
        self._set("writes", recent + [now.isoformat()])
        return True

    async def _restore_floor(self, floor: float) -> bool:
        if not pc.local_route_available(self.hass, self.entry):
            _LOGGER.warning("HOLD floor restore skipped: local proxy route unavailable")
            return False
        try:
            return await self._write_verified(floor)
        except Exception as err:  # keep the primary failure and the safety state
            _LOGGER.warning("HOLD floor restore write failed: %s", err)
            return False

    async def _fail_safe(self, floor: float, reason: str) -> bool:
        if await self._restore_floor(floor):
            self._set("active_target_pct", None)
        minutes = self._option("hold_cooldown_minutes", _DEFAULT_COOLDOWN_MIN)
        self._set("cooldown_until", (_now() + timedelta(minutes=minutes)).isoformat())
        schedule = getattr(self.sensor, "_schedule_forecast_retry", None)
        if callable(schedule):
            schedule(1.0)
        _LOGGER.warning("HOLD disabled for cooldown after %s; planner replan requested", reason)
        return False

    async def _write_target(self, target: float, floor: float, holding: bool) -> bool:
        if not self._take_write_slot():
            return await self._fail_safe(floor, "bat_min write rate limit")
        try:
            verified = await self._write_verified(target)
        except Exception as err:
            return await self._fail_safe(floor, f"bat_min write dropped ({err})")
        if not verified:
            return await self._fail_safe(floor, "bat_min readback timeout")
        self._set("active_target_pct", target if holding else None)
        return True

    async def apply_action(self, action: str, current_soc_pct: Optional[float]) -> bool:
        """Apply the HOLD target, or release to the remembered operator floor."""
        if self._write_lock.locked():
            _LOGGER.debug("HOLD %s skipped: a bat_min write is still being verified", action)
            return False
        async with self._write_lock:
            return await self._apply_action(action, current_soc_pct)

    async def _apply_action(self, action: str, current_soc_pct: Optional[float]) -> bool:
        if not pc.local_route_available(self.hass, self.entry):
            _LOGGER.warning("HOLD skipped because local proxy control is unavailable")
            return False
        live = self._read_live()
        floor = self.observe_live_floor(live)
        if floor is None:
            _LOGGER.warning("HOLD skipped because operator bat_min floor is unavailable")
            return False
        target = self._target_for(action, floor, current_soc_pct)
        if target is None:
            return False
        holding = str(action).lower() == "hold"
        if live is not None and math.isclose(live, target, abs_tol=0.01):
            self._set("active_target_pct", target if holding else None)
            return True
        return await self._write_target(target, floor, holding)

    async def restore_after_restart(self) -> bool:
        """Once after start: return an interrupted HOLD to the saved floor."""
        async with self._write_lock:
            return await self._restore_after_restart()

    async def _restore_after_restart(self) -> bool:
        await self.async_load()
        target, floor = self.active_target_pct, self.user_floor_pct
        if target is None or floor is None:
            self.recovered = True
            return True
        if not pc.local_route_available(self.hass, self.entry):
            _LOGGER.warning("HOLD restart restore deferred: local proxy control unavailable")
            return False
        try:
            ok = await self._write_verified(floor)
        except Exception as err:
            return await self._fail_safe(floor, f"restart restore failed ({err})")
        if not ok:
            return await self._fail_safe(floor, "restart restore timeout")
        self._set("active_target_pct", None)
        self.recovered = True
        return True

    async def async_recover_once(self) -> bool:
        """Restore after a restart unless that already happened."""
        if self.recovered:
            return True
        return await self.restore_after_restart()


def controller_for_sensor(sensor: Any) -> Optional[BatteryHoldController]:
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
