"""Auto-switch helpers extracted from legacy battery forecast."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple, Union

from homeassistant.helpers.event import async_call_later, async_track_point_in_time
from homeassistant.util import dt as dt_util

from ...const import CONF_AUTO_MODE_SWITCH, DOMAIN
from ...ev import backup_guard
from ..types import (
    CBB_MODE_SERVICE_MAP,
    INTERVAL_MINUTES,
    SERVICE_MODE_HOME_1,
    SERVICE_MODE_HOME_2,
    SERVICE_MODE_HOME_3,
    SERVICE_MODE_HOME_UPS,
)
from ..utils_common import parse_timeline_timestamp
from .precedence_contract import PrecedenceLevel
from .battery_hold import controller_for_sensor

_async_track_time_interval: Optional[
    Callable[
        [
            Any,
            Callable[[datetime], Coroutine[Any, Any, None] | None],
            timedelta,
        ],
        Callable[[], None],
    ]
]

try:
    from homeassistant.helpers.event import (
        async_track_time_interval as _async_track_time_interval,
    )  # type: ignore
except Exception:  # pragma: no cover
    _async_track_time_interval = None


_LOGGER = logging.getLogger(__name__)
# Operator-selected anti-flapping policy for all automatic/manual mode changes.
MIN_AUTO_SWITCH_INTERVAL_MINUTES = 5
# A mode the user set by hand stays at least this long, then to the next slot
# boundary: long enough for the next planner run to start from it, short
# enough that a forgotten manual mode does not outlive the plan.
MANUAL_HOLD_MINUTES = 15
# The box applies a requested mode within about a minute (mode_reaction_time
# is ~52 s on the reference box); a change later than this after our request
# was not ours.
OWN_REQUEST_TOLERANCE = timedelta(minutes=5)
WATCHDOG_WARNING_COOLDOWN_SECONDS = 300.0


# Reason code constants for switch decisions
REASON_WATCHDOG_ENFORCEMENT = "watchdog_enforcement"
REASON_SCHEDULED_SWITCH = "scheduled_switch"
REASON_CURRENT_BLOCK = "current_planned_block"
REASON_MANUAL_OVERRIDE = "manual_override"
REASON_GUARD_LOCK = "guard_lock"
REASON_EV_BACKUP_OVERLOAD = "ev_backup_overload"
REASON_EV_BACKUP_PRESTART = "ev_backup_prestart"


@dataclass(slots=True)
class SwitchContext:
    """Context for a mode switch decision with precedence information.

    Propagates reason codes and precedence levels from decision engine
    to switch executor for debugging and race condition prevention.
    """

    reason_code: str
    precedence_level: int = PrecedenceLevel.AUTO_SWITCH
    precedence_name: str = "AUTO_SWITCH"
    decision_source: str = "auto_switch"  # auto_switch | mode_guard | watchdog | manual
    locked_by_higher_precedence: bool = False
    details: Dict[str, Any] = field(default_factory=dict)

    def to_log_string(self) -> str:
        """Return human-readable context for logging."""
        locked = " [LOCKED]" if self.locked_by_higher_precedence else ""
        return f"{self.reason_code} ({self.decision_source}, precedence={self.precedence_name}){locked}"


def _get_last_mode_change_time(sensor: Any) -> Optional[datetime]:
    if not sensor._hass:  # pylint: disable=protected-access
        return None
    if not hasattr(sensor._hass, "states"):  # pylint: disable=protected-access
        return None
    entity_id = (
        f"sensor.oig_{sensor._box_id}_box_prms_mode"  # pylint: disable=protected-access
    )
    state = sensor._hass.states.get(entity_id)  # pylint: disable=protected-access
    if not state:
        return None
    try:
        dt = state.last_changed or state.last_updated
        if not isinstance(dt, datetime):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=dt_util.UTC)
        return dt_util.as_local(dt)
    except Exception:
        return None


def auto_mode_switch_enabled(sensor: Any) -> bool:
    if not sensor._config_entry:  # pylint: disable=protected-access
        _LOGGER.debug("[AutoModeSwitch] Disabled: sensor has no config_entry")
        return False

    entry = sensor._config_entry  # pylint: disable=protected-access
    options = getattr(entry, "options", None) or {}
    data = getattr(entry, "data", None) or {}

    if CONF_AUTO_MODE_SWITCH in options:
        enabled = bool(options.get(CONF_AUTO_MODE_SWITCH, False))
        _LOGGER.debug(
            "[AutoModeSwitch] Config source=options, %s=%s",
            CONF_AUTO_MODE_SWITCH,
            enabled,
        )
        return enabled

    if CONF_AUTO_MODE_SWITCH in data:
        enabled = bool(data.get(CONF_AUTO_MODE_SWITCH, False))
        _LOGGER.warning(
            "[OIG_CLOUD_WARNING][component=planner][corr=na][run=na] "
            + "[AutoModeSwitch] Using legacy config source=data for %s=%s (entry.options missing key)",
            CONF_AUTO_MODE_SWITCH,
            enabled,
        )
        return enabled

    _LOGGER.debug(
        "[AutoModeSwitch] Disabled: %s not found in options/data (options_keys=%s)",
        CONF_AUTO_MODE_SWITCH,
        sorted(options.keys()),
    )
    return False


def normalize_service_mode(
    sensor: Any, mode_value: Optional[Union[str, int]]
) -> Optional[str]:
    _ = sensor
    if mode_value is None:
        return None
    if isinstance(mode_value, int):
        return CBB_MODE_SERVICE_MAP.get(mode_value)

    mode_str = str(mode_value).strip()
    if not mode_str:
        return None
    upper = mode_str.upper()
    legacy_map = {
        "HOME I": SERVICE_MODE_HOME_1,
        "HOME 1": SERVICE_MODE_HOME_1,
        "HOME II": SERVICE_MODE_HOME_2,
        "HOME 2": SERVICE_MODE_HOME_2,
        "HOME III": SERVICE_MODE_HOME_3,
        "HOME 3": SERVICE_MODE_HOME_3,
        "HOME UPS": SERVICE_MODE_HOME_UPS,
    }
    if upper in legacy_map:
        return legacy_map[upper]

    title = mode_str.title()
    if title in legacy_map.values():  # pragma: no cover - unreachable with current map
        return title

    return None


def get_current_box_mode(sensor: Any) -> Optional[str]:
    if not sensor._hass:  # pylint: disable=protected-access
        return None
    entity_id = (
        f"sensor.oig_{sensor._box_id}_box_prms_mode"  # pylint: disable=protected-access
    )
    state = sensor._hass.states.get(entity_id)  # pylint: disable=protected-access
    if not state or not state.state:
        return None
    return normalize_service_mode(sensor, state.state)


def cancel_auto_switch_schedule(sensor: Any) -> None:
    if sensor._auto_switch_handles:  # pylint: disable=protected-access
        for unsub in sensor._auto_switch_handles:  # pylint: disable=protected-access
            try:
                unsub()
            except Exception as err:
                _LOGGER.debug("Failed to cancel scheduled auto switch: %s", err)
    sensor._auto_switch_handles = []  # pylint: disable=protected-access
    clear_auto_switch_retry(sensor)


def clear_auto_switch_retry(sensor: Any) -> None:
    if not sensor._auto_switch_retry_unsub:  # pylint: disable=protected-access
        return
    try:
        sensor._auto_switch_retry_unsub()  # pylint: disable=protected-access
    except Exception as err:
        _LOGGER.debug("Failed to cancel delayed auto switch sync: %s", err)
    finally:
        sensor._auto_switch_retry_unsub = None  # pylint: disable=protected-access


def start_auto_switch_watchdog(sensor: Any) -> None:
    """Ensure periodic enforcement of planned modes is running."""
    if (
        not sensor._hass  # pylint: disable=protected-access
        or sensor._auto_switch_watchdog_unsub  # pylint: disable=protected-access
        or not auto_mode_switch_enabled(sensor)
    ):
        if not sensor._hass:  # pylint: disable=protected-access
            _LOGGER.debug("[AutoModeSwitch] Watchdog not started: hass unavailable")
        elif sensor._auto_switch_watchdog_unsub:  # pylint: disable=protected-access
            _LOGGER.debug("[AutoModeSwitch] Watchdog already running")
        else:
            _LOGGER.debug("[AutoModeSwitch] Watchdog not started: auto switch disabled")
        return

    if _async_track_time_interval is None:
        _LOGGER.debug(
            "[AutoModeSwitch] async_track_time_interval unavailable; watchdog disabled"
        )
        return

    async def _tick(now: datetime) -> None:
        await auto_switch_watchdog_tick(sensor, now)

    try:
        sensor._auto_switch_watchdog_unsub = (
            _async_track_time_interval(  # pylint: disable=protected-access
                sensor._hass,  # pylint: disable=protected-access
                _tick,
                sensor._auto_switch_watchdog_interval,  # pylint: disable=protected-access
            )
        )
    except Exception as err:  # pragma: no cover - timer infra unavailable
        _LOGGER.debug("[AutoModeSwitch] Watchdog start failed: %s", err)
        return
    _LOGGER.debug(
        "[AutoModeSwitch] Watchdog started (interval=%ss)",
        int(
            sensor._auto_switch_watchdog_interval.total_seconds()
        ),  # pylint: disable=protected-access
    )


def stop_auto_switch_watchdog(sensor: Any) -> None:
    """Stop watchdog if running."""
    if sensor._auto_switch_watchdog_unsub:  # pylint: disable=protected-access
        sensor._auto_switch_watchdog_unsub()  # pylint: disable=protected-access
        sensor._auto_switch_watchdog_unsub = None  # pylint: disable=protected-access
        _LOGGER.debug("[AutoModeSwitch] Watchdog stopped")


def _log_watchdog_correction(
    sensor: Any, current_mode: Optional[str], desired_mode: str, context: SwitchContext
) -> None:
    log_rl = getattr(sensor, "_log_rate_limited", None)
    if log_rl:
        log_rl(
            "auto_mode_switch_watchdog_correction",
            "warning",
            "[AutoModeSwitch] Watchdog correcting mode from %s -> %s (%s)",
            current_mode or "unknown",
            desired_mode,
            context.to_log_string(),
            cooldown_s=WATCHDOG_WARNING_COOLDOWN_SECONDS,
        )
        return

    _LOGGER.debug(
        "[AutoModeSwitch] Watchdog correcting mode from %s -> %s (%s)",
        current_mode or "unknown",
        desired_mode,
        context.to_log_string(),
    )


def _planned_mode_now(
    sensor: Any, now: datetime
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The timeline and the mode it plans now; no mode without a timeline."""
    timeline, _ = get_mode_switch_timeline(sensor)
    if not timeline:
        return timeline, None
    return timeline, get_planned_mode_for_time(sensor, now, timeline)


async def _maintain_planned_mode(
    sensor: Any, now: datetime, timeline: List[Dict[str, Any]], mode: str
) -> None:
    """The box is in the planned mode: keep its battery action and charge current."""
    await _apply_planned_battery_action(sensor, now, timeline)
    if mode == "Home UPS":
        await ensure_ups_charge_current(sensor, now)


async def auto_switch_watchdog_tick(sensor: Any, now: datetime) -> None:
    """Periodic check that correct mode is applied."""
    if not auto_mode_switch_enabled(sensor):
        stop_auto_switch_watchdog(sensor)
        return

    if await enforce_ev_backup_ups(sensor, now):
        return

    timeline, desired_mode = _planned_mode_now(sensor, now)
    if not desired_mode:
        return

    current_mode = get_current_box_mode(sensor)
    if current_mode == desired_mode:
        await _maintain_planned_mode(sensor, now, timeline, desired_mode)
        return

    context = SwitchContext(
        reason_code=REASON_WATCHDOG_ENFORCEMENT,
        precedence_level=PrecedenceLevel.AUTO_SWITCH,
        precedence_name=PrecedenceLevel.AUTO_SWITCH.name,
        decision_source="watchdog",
        details={
            "current_mode": current_mode,
            "desired_mode": desired_mode,
        },
    )
    _log_watchdog_correction(sensor, current_mode, desired_mode, context)
    await ensure_current_mode(
        sensor, desired_mode, "watchdog enforcement", context=context
    )
    await _apply_planned_battery_action(sensor, now, timeline)


def _battery_actions_enabled(sensor: Any) -> bool:
    options = _entry_options(sensor)
    return bool(options.get("battery_hold_planning") or options.get("battery_export_planning"))


def _hold_controller_in_use(sensor: Any) -> Any:
    """The HOLD executor while an action is enabled or a HOLD still needs releasing.

    With both options off nothing runs: no reads, no state, no writes.
    """
    controller = controller_for_sensor(sensor)
    if controller is None:
        return None
    if _battery_actions_enabled(sensor) or controller.holding:
        return controller
    return None


def _battery_soc_pct(sensor: Any) -> Optional[float]:
    get_current = getattr(sensor, "_get_current_battery_capacity", None)
    get_maximum = getattr(sensor, "_get_max_battery_capacity", None)
    if not callable(get_current) or not callable(get_maximum):
        return None
    current, maximum = get_current(), get_maximum()
    if current is None or not maximum:
        return None
    return current * 100.0 / maximum


async def _apply_planned_battery_action(
    sensor: Any, now: datetime, timeline: List[Dict[str, Any]]
) -> None:
    action = _planned_battery_action_for_time(now, timeline)
    if action != "export":
        await _stop_planned_export(sensor, "planner action changed")
    if action is None:
        return
    if action == "hold" and get_current_box_mode(sensor) != SERVICE_MODE_HOME_1:
        return
    if not await _apply_local_battery_action(sensor, action):
        return
    if action == "export":
        await _start_planned_export(sensor, now, timeline)


async def _apply_local_battery_action(sensor: Any, action: str) -> bool:
    controller = _hold_controller_in_use(sensor)
    if controller is None:
        return True
    if not await controller.async_recover_once():
        return False
    if await controller.apply_action(action, _battery_soc_pct(sensor)):
        return True
    if action == "export":
        await _stop_planned_export(sensor, "local HOLD release unavailable")
    return False


def _export_manager(sensor: Any) -> Any:
    hass = getattr(sensor, "_hass", None)
    entry = getattr(sensor, "_config_entry", None)
    if hass is None or entry is None:
        return None
    entry_id = getattr(entry, "entry_id", None)
    if not entry_id:
        return None
    return hass.data.get(DOMAIN, {}).get(entry_id, {}).get("battery_export")


async def _stop_planned_export(sensor: Any, reason: str) -> None:
    manager = _export_manager(sensor)
    if manager is None or not manager.active:
        sensor._planned_export_window = None
        return
    try:
        await manager.async_request_stop(reason)
    except Exception as err:  # safety stop remains pending in the manager
        _LOGGER.warning("[AutoModeSwitch] Planned battery export stop failed: %s", err)
    sensor._planned_export_window = None


def _export_cap_w(sensor: Any) -> float:
    return max(0.0, float(_entry_options(sensor).get("proxy_export_limit_w", 0) or 0))


def _export_capability_ok(sensor: Any, entry: Any, hass: Any) -> bool:
    from ...control import proxy_control as pc

    controller = controller_for_sensor(sensor)
    return bool(
        _entry_options(sensor).get("battery_export_planning", False)
        and _export_cap_w(sensor) > 0
        and pc.control_enabled(entry)
        and pc.local_route_available(hass, entry)
        and not (controller and controller.capabilities_disabled)
        and get_current_box_mode(sensor) == SERVICE_MODE_HOME_1
    )


def _interval_start(interval: Dict[str, Any]) -> Optional[datetime]:
    timestamp = interval.get("time") or interval.get("timestamp")
    return parse_timeline_timestamp(timestamp) if timestamp else None


def _current_slot_index(now: datetime, timeline: List[Dict[str, Any]]) -> Optional[int]:
    selected: Optional[int] = None
    for index, interval in enumerate(timeline):
        start = _interval_start(interval)
        if start is None:
            continue
        if start <= now:
            selected = index
        elif selected is not None:
            break
    return selected


def _export_run_end(timeline: List[Dict[str, Any]], index: int) -> Optional[datetime]:
    """End of the contiguous EXPORT run that contains slot ``index``."""
    last = index
    for later in range(index + 1, len(timeline)):
        if str(timeline[later].get("battery_action", "")).lower() != "export":
            break
        last = later
    start = _interval_start(timeline[last])
    return None if start is None else start + timedelta(minutes=INTERVAL_MINUTES)


def _planned_export_request(
    sensor: Any, now: datetime, timeline: List[Dict[str, Any]]
) -> Optional[Tuple[int, datetime]]:
    """(power W capped by the inverter limit, end of the run), or None."""
    index = _current_slot_index(now, timeline)
    if index is None:
        return None
    planned = max(0.0, float(timeline[index].get("battery_export_power_w", 0) or 0))
    power = min(_export_cap_w(sensor), planned)
    until = _export_run_end(timeline, index)
    if power < 1 or until is None:
        return None
    return max(1, int(round(power))), until


async def _start_planned_export(
    sensor: Any, now: datetime, timeline: List[Dict[str, Any]]
) -> None:
    entry = getattr(sensor, "_config_entry", None)
    hass = getattr(sensor, "_hass", None)
    manager = _export_manager(sensor)
    if entry is None or hass is None or manager is None:
        return
    if not _export_capability_ok(sensor, entry, hass):
        await _stop_planned_export(sensor, "export capability unavailable")
        return
    request = _planned_export_request(sensor, now, timeline)
    if request is None:
        await _stop_planned_export(sensor, "no planned export now")
        return
    target_power, until = request
    fingerprint = (target_power, until.isoformat())
    if manager.stop_in_progress or (
        manager.active and getattr(sensor, "_planned_export_window", None) == fingerprint
    ):
        return
    try:
        await hass.services.async_call(
            DOMAIN,
            "battery_export",
            {"limit": target_power, "until": until, "acknowledgement": True, "warning": True},
            blocking=True,
        )
        sensor._planned_export_window = fingerprint
    except Exception as err:
        sensor._planned_export_window = None
        _LOGGER.warning("[AutoModeSwitch] Planned battery export start failed: %s", err)


async def _release_hold_before_charge(sensor: Any) -> None:
    """A raised bat_min would inhibit the charge: release it before Home UPS."""
    controller = controller_for_sensor(sensor)
    if controller is None or not controller.holding:
        return
    if not await controller.async_recover_once():
        return
    await controller.apply_action("charge", _battery_soc_pct(sensor))


def _entry_options(sensor: Any) -> Dict[str, Any]:
    entry = getattr(sensor, "_config_entry", None)
    return dict(getattr(entry, "options", None) or {})


def _ev_on_home_battery(sensor: Any) -> bool:
    """The car heats at the lowest current from the home battery (ev.control)."""
    hass = getattr(sensor, "_hass", None)
    entry = getattr(sensor, "_config_entry", None)
    entry_id = getattr(entry, "entry_id", None)
    if hass is None or not entry_id:
        return False
    from ...ev.runtime import get_ev_runtime

    runtime = get_ev_runtime(hass, entry_id)
    controller = getattr(runtime, "controller", None)
    check = getattr(controller, "on_home_battery", None)
    return bool(check()) if callable(check) else False


def ev_backup_car_drawing(sensor: Any) -> bool:
    """The car on the box's backup output needs Home UPS now.

    It draws power, unless it heats at the lowest current from the home
    battery: then only an inverter overload the box reports counts.
    """
    try:
        hass = getattr(sensor, "_hass", None)
        options = _entry_options(sensor)
        if not backup_guard.car_drawing(hass, options):
            return False
        if _ev_on_home_battery(sensor):
            return backup_guard.inverter_overloaded(hass, getattr(sensor, "_box_id", None))
        return True
    except Exception:  # never let the car stop a mode change
        return False


async def request_ev_backup_ups(sensor: Any, reason_code: str, details: Dict[str, Any]) -> None:
    """Ask for Home UPS now, past the anti-flapping interval and a manual hold.

    The car on the backup output overloads the inverter in any other mode, so
    this is protection, not a plan decision.
    """
    if get_current_box_mode(sensor) == SERVICE_MODE_HOME_UPS:
        return
    context = SwitchContext(
        reason_code=reason_code,
        precedence_level=PrecedenceLevel.AUTO_SWITCH,
        precedence_name=PrecedenceLevel.AUTO_SWITCH.name,
        decision_source="ev_backup_guard",
        details=details,
    )
    await execute_mode_change(sensor, SERVICE_MODE_HOME_UPS, reason_code, context=context)


async def enforce_ev_backup_ups(sensor: Any, now: datetime) -> bool:
    """Watchdog step for a car on the backup output.

    True while the car draws: then the box stays in (or is forced to) Home UPS
    and the plan's own mode waits.
    """
    options = _entry_options(sensor)
    if not backup_guard.on_backup(options):
        return False
    hass = getattr(sensor, "_hass", None)
    drawing = ev_backup_car_drawing(sensor)
    in_ups = get_current_box_mode(sensor) == SERVICE_MODE_HOME_UPS
    timer = getattr(sensor, "_ev_overload_timer", None)
    if timer is None:
        timer = backup_guard.OverloadTimer()
        sensor._ev_overload_timer = timer
    if timer.due(now, drawing, in_ups):
        _LOGGER.warning(
            "[AutoModeSwitch] Car on the backup output draws %.1f kW in %s since %s: forcing Home UPS",
            backup_guard.car_draw_kw(hass, options) or 0.0,
            get_current_box_mode(sensor),
            timer.since.isoformat() if timer.since else "?",
        )
        await request_ev_backup_ups(
            sensor,
            REASON_EV_BACKUP_OVERLOAD,
            {"since": timer.since.isoformat() if timer.since else None},
        )
    if drawing:
        await _serve_drawing_car(sensor, now, in_ups)
    return drawing


async def _serve_drawing_car(sensor: Any, now: datetime, in_ups: bool) -> None:
    """The car on the backup output wins: no battery export, breaker-limited charge."""
    await _stop_planned_export(sensor, "EV backup priority")
    if in_ups:
        await ensure_ups_charge_current(sensor, now)


# Every mode change ends with the box resetting its AC charge current to 50 A
# (inverter command MUCHGC0500). A Home UPS the integration did not enter
# itself (restart, manual switch) therefore runs at 50 A unless the configured
# current is written again; this is done once per Home UPS stretch, after the
# box finished applying the mode.
UPS_CHARGE_SETTLE = timedelta(minutes=2)


# With the car on the backup output charging in Home UPS, the battery charge
# current is recomputed at most this often while the load moves.
UPS_CHARGE_CAR_REFRESH = timedelta(minutes=5)
# A breaker-limited current is rewritten only when it moved at least this much.
UPS_CHARGE_CAR_STEP_A = 10


def _sensor_watts(hass: Any, entity_id: str) -> Optional[float]:
    state = hass.states.get(entity_id) if hass is not None else None
    if state is None:
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def _car_limited_charge_amps(sensor: Any, hass: Any, box_id: str, wanted: int) -> int:
    """The Home UPS charge current that fits the breaker next to the charging car."""
    from ...control import proxy_control as pc

    backup = _sensor_watts(hass, f"sensor.oig_{box_id}_actual_aco_p")
    non_backup = _sensor_watts(hass, f"sensor.oig_{box_id}_actual_acinb_wtotal")
    house = None if backup is None or non_backup is None else backup + non_backup
    voltage = pc.read_proxy_number(hass, box_id, pc.PARAM_BAT_VOLTAGE)
    return backup_guard.battery_charge_amps_for_breaker(
        _entry_options(sensor), house, voltage, wanted
    )


def _safe_car_limited_charge_amps(sensor: Any, hass: Any, box_id: str, wanted: int) -> int:
    try:
        return _car_limited_charge_amps(sensor, hass, box_id, wanted)
    except Exception as err:  # keep the configured current
        _LOGGER.debug("[AutoModeSwitch] Breaker limit for the car skipped: %s", err)
        return wanted


def _shield_busy(shield: Any) -> bool:
    return shield is not None and bool(
        getattr(shield, "pending", None) or getattr(shield, "queue", None) or getattr(shield, "running", None)
    )


async def ensure_ups_charge_current(sensor: Any, now: datetime) -> bool:
    """Write the configured Home UPS charge current once per Home UPS stretch.

    While the car on the backup output charges, the current is the one the
    main breaker leaves next to the house and the car, refreshed when it moves.
    """
    hass = getattr(sensor, "_hass", None)
    entry = getattr(sensor, "_config_entry", None)
    box_id = getattr(sensor, "_box_id", None)
    if hass is None or entry is None or not box_id:
        return False
    from ...control import proxy_control as pc

    try:
        amps = pc.ups_charge_current(hass, entry, box_id)
        current = pc.read_proxy_number(hass, box_id, pc.PARAM_CHARGE_CURRENT)
    except Exception as err:  # proxy entities missing: nothing to do
        _LOGGER.debug("[AutoModeSwitch] UPS charge current check skipped: %s", err)
        return False
    if not amps:
        return False
    car = ev_backup_car_drawing(sensor)
    if car:
        amps = _safe_car_limited_charge_amps(sensor, hass, box_id, amps)
    if current is not None and abs(current - amps) < 1:
        return False
    since = _get_last_mode_change_time(sensor)
    if since is None or now - since < UPS_CHARGE_SETTLE:
        return False
    if _charge_write_redundant(sensor, since, car, current, amps, now):
        return False
    if _shield_busy(get_service_shield(sensor)):
        return False  # our own mode/charge steps are still running
    sensor._ups_charge_sent_for = (since, car)
    sensor._ups_charge_sent_amps = amps
    if car:
        sensor._ups_charge_car_sent_at = now
    try:
        await hass.services.async_call(
            DOMAIN, "set_box_mode", {"charge_current": amps, "acknowledgement": True}, blocking=False
        )
    except Exception as err:  # never break the watchdog
        _LOGGER.warning("[AutoModeSwitch] UPS charge current write failed: %s", err)
        return False
    _LOGGER.info(
        "[AutoModeSwitch] Home UPS at %s A%s: writing %s A",
        current,
        " with the car charging on the backup output" if car else " after a mode change",
        amps,
    )
    return True


def _charge_write_redundant(
    sensor: Any,
    since: datetime,
    car: bool,
    current: Optional[float],
    amps: int,
    now: datetime,
) -> bool:
    """True when this Home UPS stretch already got this current.

    Compared per current, not once per stretch: the box reports a 6 A limit
    while it formats the battery (FMT) and 125 A again afterwards, all inside
    one Home UPS stretch; 29. 11. 2026 the 6 A written then stayed for good.
    """
    sent = getattr(sensor, "_ups_charge_sent_for", None)
    if sent == (since, False) and getattr(sensor, "_ups_charge_sent_amps", None) == amps:
        return True
    if not car or sent != (since, True):
        return False
    last_at = getattr(sensor, "_ups_charge_car_sent_at", None)
    recent = last_at is not None and now - last_at < UPS_CHARGE_CAR_REFRESH
    small_step = current is not None and abs(current - amps) < UPS_CHARGE_CAR_STEP_A
    return recent or small_step


def get_planned_mode_for_time(
    sensor: Any, reference_time: datetime, timeline: List[Dict[str, Any]]
) -> Optional[str]:
    """Return planned mode for the interval covering reference_time."""
    planned_mode: Optional[str] = None

    entries = _iter_timeline_entries(sensor, timeline)
    # Each forecast row covers one planning interval, including the final row.
    # A restored/expired timeline must not authorize charging indefinitely.
    if not entries or reference_time >= entries[-1][0] + timedelta(minutes=INTERVAL_MINUTES):
        return None

    first_mode: Optional[str] = None
    for start_dt, mode_label in entries:
        if first_mode is None:
            first_mode = mode_label

        if start_dt <= reference_time:
            planned_mode = mode_label
            continue

        break

    # At an interval edge the timeline's first entry can be a minute in the
    # future (current partial interval dropped); fall back to the earliest known
    # mode so the watchdog still enforces it instead of giving up (None).
    return planned_mode if planned_mode is not None else first_mode


def _planned_battery_action_for_time(
    reference_time: datetime, timeline: List[Dict[str, Any]]
) -> Optional[str]:
    """Return the battery action for the slot; older timelines have none."""
    selected: Optional[str] = None
    for interval in timeline:
        timestamp = interval.get("time") or interval.get("timestamp")
        if not timestamp:
            continue
        start = parse_timeline_timestamp(timestamp)
        if start is None or start > reference_time:
            break
        action = interval.get("battery_action")
        if isinstance(action, str):
            selected = action.lower()
    return selected


def schedule_auto_switch_retry(sensor: Any, delay_seconds: float) -> None:
    if not sensor._hass or delay_seconds <= 0:  # pylint: disable=protected-access
        return
    if sensor._auto_switch_retry_unsub:  # pylint: disable=protected-access
        return

    def _retry(now: datetime) -> None:
        sensor._auto_switch_retry_unsub = None  # pylint: disable=protected-access
        sensor._create_task_threadsafe(
            update_auto_switch_schedule, sensor
        )  # pylint: disable=protected-access

    sensor._auto_switch_retry_unsub = (
        async_call_later(  # pylint: disable=protected-access
            sensor._hass, delay_seconds, _retry  # pylint: disable=protected-access
        )
    )
    log_rl = getattr(sensor, "_log_rate_limited", None)
    if log_rl:
        log_rl(
            "auto_mode_switch_delay_sync",
            "debug",
            "[AutoModeSwitch] Delaying auto-switch sync by %.0f seconds",
            delay_seconds,
            cooldown_s=60.0,
        )


def get_mode_switch_offset(
    sensor: Any, from_mode: Optional[str], to_mode: str
) -> float:
    """Return reaction-time offset based on shield tracker statistics."""
    fallback = 180.0
    if (
        sensor._config_entry and sensor._config_entry.options
    ):  # pylint: disable=protected-access
        fallback = float(
            sensor._config_entry.options.get(  # pylint: disable=protected-access
                "auto_mode_switch_lead_seconds",
                sensor._config_entry.options.get(  # pylint: disable=protected-access
                    "autonomy_switch_lead_seconds", 180.0
                ),
            )
        )
    if (
        not from_mode or not sensor._hass or not sensor._config_entry
    ):  # pylint: disable=protected-access
        return fallback

    try:
        service_shield = _entry_runtime_data(sensor).get("service_shield")
        mode_tracker = getattr(service_shield, "mode_tracker", None)
        if not mode_tracker:
            return fallback

        offset_seconds = mode_tracker.get_offset_for_scenario(from_mode, to_mode)
        if offset_seconds is None or offset_seconds <= 0:
            return fallback

        return float(offset_seconds)
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.warning(
            "[OIG_CLOUD_WARNING][component=planner][corr=na][run=na] "
            + "[AutoModeSwitch] Failed to read mode switch offset %s→%s: %s",
            from_mode,
            to_mode,
            err,
        )
        return fallback


def get_service_shield(sensor: Any) -> Optional[Any]:
    """Safe helper to get ServiceShield instance."""
    if not sensor._hass or not sensor._config_entry:  # pylint: disable=protected-access
        return None

    return _entry_runtime_data(sensor).get("service_shield")


def _entry_runtime_data(sensor: Any) -> Dict[str, Any]:
    """The integration's runtime data for this entry; empty for an entry without ID."""
    entry_id = getattr(sensor._config_entry, "entry_id", None)  # pylint: disable=protected-access
    if not entry_id:
        return {}
    return sensor._hass.data.get(DOMAIN, {}).get(entry_id, {})  # pylint: disable=protected-access


async def _prepare_for_box_mode(sensor: Any, target_mode: str) -> None:
    """End the battery actions the new box mode cannot carry.

    A raised bat_min would inhibit the charge Home UPS is entered for, and a
    battery export runs only in Home 1.
    """
    if target_mode == SERVICE_MODE_HOME_UPS:
        await _release_hold_before_charge(sensor)
    if target_mode != SERVICE_MODE_HOME_1:
        await _stop_planned_export(sensor, "box mode leaving Home 1")


def _car_keeps_home_ups(sensor: Any, target_mode: str, reason: str) -> bool:
    """True while the car charging on the backup output forbids leaving Home UPS."""
    if target_mode != SERVICE_MODE_HOME_UPS and ev_backup_car_drawing(sensor):
        _LOGGER.info(
            "[AutoModeSwitch] Keeping Home UPS (%s wanted %s): the car on the backup output is charging",
            reason,
            target_mode,
        )
        return True
    return False


def _shield_processing_mode_change(sensor: Any, target_mode: str, reason: str) -> bool:
    service_shield = get_service_shield(sensor)
    if service_shield and hasattr(service_shield, "has_pending_mode_change"):
        if service_shield.has_pending_mode_change(target_mode):
            _LOGGER.debug(
                "[AutoModeSwitch] Skipping %s (%s) - shield already processing mode change",
                target_mode,
                reason,
            )
            return True
    return False


async def execute_mode_change(
    sensor: Any,
    target_mode: str,
    reason: str,
    context: Optional[SwitchContext] = None,
) -> Optional[SwitchContext]:
    """Execute a mode change with optional precedence context.

    Args:
        sensor: The sensor instance
        target_mode: Target mode to switch to
        reason: Human-readable reason string
        context: Optional SwitchContext with precedence information

    Returns:
        The SwitchContext used (or created) for this switch, for chaining
    """
    if (
        not sensor._hass or not sensor._side_effects_enabled
    ):  # pylint: disable=protected-access
        return context

    now = dt_util.now()
    await _prepare_for_box_mode(sensor, target_mode)
    if _car_keeps_home_ups(sensor, target_mode, reason):
        return context
    if _shield_processing_mode_change(sensor, target_mode, reason):
        return context

    if (
        sensor._last_auto_switch_request  # pylint: disable=protected-access
        and sensor._last_auto_switch_request[0]
        == target_mode  # pylint: disable=protected-access
        and (now - sensor._last_auto_switch_request[1]).total_seconds()
        < 90  # pylint: disable=protected-access
    ):
        _LOGGER.debug(
            "[AutoModeSwitch] Skipping duplicate request for %s (%s)",
            target_mode,
            reason,
        )
        return context

    # Create default context if not provided
    if context is None:
        context = SwitchContext(
            reason_code=reason,
            precedence_level=PrecedenceLevel.AUTO_SWITCH,
            precedence_name=PrecedenceLevel.AUTO_SWITCH.name,
            decision_source="auto_switch",
        )

    try:
        await sensor._hass.services.async_call(  # pylint: disable=protected-access
            DOMAIN,
            "set_box_mode",
            {
                "mode": target_mode,
                "acknowledgement": True,
            },
            blocking=False,
        )
        sensor._last_auto_switch_request = (
            target_mode,
            now,
        )  # pylint: disable=protected-access
        _LOGGER.info(
            "[AutoModeSwitch] Requested mode '%s' - %s",
            target_mode,
            context.to_log_string(),
        )
        return context
    except Exception as err:
        _LOGGER.error(
            "[OIG_CLOUD_ERROR][component=planner][corr=na][run=na] "
            + "[AutoModeSwitch] Failed to switch to %s: %s",
            target_mode,
            err,
            exc_info=True,
        )
        return context


def manual_hold_until(sensor: Any) -> Optional[datetime]:
    """End of the hold on a mode the user set by hand, or None when it was ours.

    A change counts as manual when it came after the integration's last
    request and the integration had asked for something else: its last
    request was another mode, or that mode long before the box reported the
    change. A box that has not changed since the request is still applying it
    (17. 11. 2026: a pending Home 1 was taken for a manual UPS and blocked the
    plan for 15 minutes). Without any request since start the origin is
    unknown (our own switch before a restart looks the same), so nothing is
    held and the 5-minute anti-flapping interval alone applies.
    """
    last_changed = _get_last_mode_change_time(sensor)
    request = getattr(sensor, "_last_auto_switch_request", None)
    if last_changed is None or not request:
        return None
    current_mode = get_current_box_mode(sensor)
    requested_mode, requested_at = request
    if last_changed <= requested_at:
        # The box has not changed since our last request: it is still
        # applying it (the proxy takes about a minute) or did not take it.
        # Nobody else changed anything, so there is nothing to hold.
        return None
    if (
        requested_mode == current_mode
        and abs((last_changed - requested_at).total_seconds())
        <= OWN_REQUEST_TOLERANCE.total_seconds()
    ):
        return None
    earliest = last_changed + timedelta(minutes=MANUAL_HOLD_MINUTES)
    boundary = earliest.replace(
        minute=(earliest.minute // INTERVAL_MINUTES) * INTERVAL_MINUTES,
        second=0,
        microsecond=0,
    )
    if boundary < earliest:
        boundary += timedelta(minutes=INTERVAL_MINUTES)
    return boundary


def _hold_manual_mode(
    sensor: Any,
    current_mode: Optional[str],
    desired_mode: str,
    reason: str,
    context: Optional[SwitchContext],
) -> bool:
    """True, with a retry at its end, while the user's manual mode is held."""
    # Re-asserting the same plan (watchdog, refresh of the current block) waits
    # out a manual change; a new plan decision at a slot boundary does not.
    if context is None or context.reason_code not in (
        REASON_WATCHDOG_ENFORCEMENT,
        REASON_CURRENT_BLOCK,
    ):
        return False
    hold_until = manual_hold_until(sensor)
    now = dt_util.now()
    if hold_until is None or now >= hold_until:
        return False
    _LOGGER.info(
        "[AutoModeSwitch] Holding manual mode %s until %s (%s wanted %s)",
        current_mode,
        hold_until.isoformat(),
        reason,
        desired_mode,
    )
    # Rebuild from the plan valid then, as the min-interval path does.
    schedule_auto_switch_retry(sensor, (hold_until - now).total_seconds())
    return True


def _defer_for_min_interval(sensor: Any, desired_mode: str, reason: str) -> bool:
    """True, with a retry at its end, while the anti-flapping interval runs."""
    last_changed = _get_last_mode_change_time(sensor)
    if not last_changed:
        return False
    now = dt_util.now()
    eligible_at = last_changed + timedelta(minutes=MIN_AUTO_SWITCH_INTERVAL_MINUTES)
    if now >= eligible_at:
        return False
    _LOGGER.info(
        "[AutoModeSwitch] Deferring mode change to %s (%s) until %s - min interval not met",
        desired_mode,
        reason,
        eligible_at.isoformat(),
    )
    # Rebuild from the current plan at expiry, never replay a stale target.
    schedule_auto_switch_retry(sensor, (eligible_at - now).total_seconds())
    return True


async def ensure_current_mode(
    sensor: Any,
    desired_mode: str,
    reason: str,
    context: Optional[SwitchContext] = None,
) -> Optional[SwitchContext]:
    current_mode = get_current_box_mode(sensor)
    if current_mode == desired_mode:
        _LOGGER.debug(
            "[AutoModeSwitch] Mode already %s (%s), no action", desired_mode, reason
        )
        return context
    if _hold_manual_mode(sensor, current_mode, desired_mode, reason, context):
        return context
    if _defer_for_min_interval(sensor, desired_mode, reason):
        return context
    return await execute_mode_change(sensor, desired_mode, reason, context=context)


def get_mode_switch_timeline(sensor: Any) -> Tuple[List[Dict[str, Any]], str]:
    """Return the best available timeline for automatic mode switching."""
    timeline = getattr(sensor, "_timeline_data", None) or []
    if timeline:
        return timeline, "hybrid"
    return [], "none"


def _iter_timeline_entries(
    sensor: Any, timeline: List[Dict[str, Any]]
) -> List[Tuple[datetime, str]]:
    entries: List[Tuple[datetime, str]] = []
    for interval in timeline:
        timestamp = interval.get("time") or interval.get("timestamp")
        mode_label = normalize_service_mode(
            sensor, interval.get("mode_name")
        ) or normalize_service_mode(sensor, interval.get("mode"))
        if not timestamp or not mode_label:
            continue

        start_dt = parse_timeline_timestamp(timestamp)
        if not start_dt:
            continue
        entries.append((start_dt, mode_label))
    return entries


def _build_schedule_events(
    sensor: Any,
    *,
    timeline: List[Dict[str, Any]],
    now: datetime,
    last_mode_change: Optional[datetime],
) -> Tuple[Optional[str], List[Tuple[datetime, str, Optional[str]]]]:
    current_mode: Optional[str] = None
    last_mode: Optional[str] = None
    scheduled_events: List[Tuple[datetime, str, Optional[str]]] = []
    # Guard eligibility depends on the box's actual confirmation time, which
    # can change after these events are built. Enforce it at execution, keeping
    # every plan transition available for a retry while its window is valid.
    _ = last_mode_change

    for start_dt, mode_label in _iter_timeline_entries(sensor, timeline):
        if start_dt <= now:
            current_mode = mode_label
            last_mode = mode_label
            continue

        if mode_label == last_mode:
            continue

        previous_mode = last_mode
        last_mode = mode_label
        scheduled_events.append((start_dt, mode_label, previous_mode))

    if current_mode:
        current_mode = get_planned_mode_for_time(sensor, now, timeline)
    return current_mode, scheduled_events


def _startup_delay_seconds(sensor: Any, now: datetime) -> Optional[float]:
    ready_at = getattr(sensor, "_auto_switch_ready_at", None)
    if not ready_at:
        return None
    if now >= ready_at:
        return None
    return (ready_at - now).total_seconds()


async def update_auto_switch_schedule(sensor: Any) -> None:
    """Sync scheduled set_box_mode calls with planned timeline."""
    cancel_auto_switch_schedule(sensor)

    if not _auto_switch_is_ready(sensor):
        stop_auto_switch_watchdog(sensor)
        return

    # Defense-in-depth: the watchdog re-asserts the planned mode every 30 s, so
    # the box can never stay diverged from the plan even if the scheduling logic
    # below early-returns (no timeline, startup delay, …). Idempotent — a no-op
    # when already running.
    start_auto_switch_watchdog(sensor)

    now = dt_util.now()
    last_mode_change = _get_last_mode_change_time(sensor)
    if last_mode_change:
        _LOGGER.debug(
            "[AutoModeSwitch] Last mode change at %s",
            last_mode_change.isoformat(),
        )

    if _handle_startup_delay(sensor, now):
        return

    timeline, timeline_source = get_mode_switch_timeline(sensor)
    if not timeline:
        _LOGGER.debug(
            "[AutoModeSwitch] No timeline available for auto switching (source=%s)",
            timeline_source,
        )
        return

    current_mode, scheduled_events = _build_schedule_events(
        sensor, timeline=timeline, now=now, last_mode_change=last_mode_change
    )

    if current_mode:
        context = SwitchContext(
            reason_code=REASON_CURRENT_BLOCK,
            precedence_level=PrecedenceLevel.AUTO_SWITCH,
            precedence_name=PrecedenceLevel.AUTO_SWITCH.name,
            decision_source="auto_switch",
            details={"timeline_source": timeline_source},
        )
        await ensure_current_mode(
            sensor, current_mode, "current planned block", context=context
        )

    if not scheduled_events:
        _LOGGER.debug("[AutoModeSwitch] No upcoming mode changes to schedule")
        start_auto_switch_watchdog(sensor)
        return

    _schedule_auto_switch_events(sensor, scheduled_events, now)
    start_auto_switch_watchdog(sensor)


def _auto_switch_is_ready(sensor: Any) -> bool:
    if not sensor._hass or not auto_mode_switch_enabled(sensor):
        _LOGGER.debug("[AutoModeSwitch] Auto mode switching disabled")
        return False
    return True


def _handle_startup_delay(sensor: Any, now: datetime) -> bool:
    wait_seconds = _startup_delay_seconds(sensor, now)
    if wait_seconds is None:
        sensor._auto_switch_ready_at = None  # pylint: disable=protected-access
        clear_auto_switch_retry(sensor)
        return False

    log_rl = getattr(sensor, "_log_rate_limited", None)
    if log_rl:
        log_rl(
            "auto_mode_switch_startup_delay",
            "debug",
            "[AutoModeSwitch] Startup delay active (%.0fs remaining)",
            wait_seconds,
            cooldown_s=60.0,
        )
    schedule_auto_switch_retry(sensor, wait_seconds)
    return True


def _schedule_auto_switch_events(
    sensor: Any,
    scheduled_events: list[tuple[datetime, str, Optional[str]]],
    now: datetime,
) -> None:
    now_dt = _coerce_datetime(now)
    for when, mode, _prev_mode in scheduled_events:
        when_dt = _coerce_datetime(when)
        adjusted_when = (
            when_dt
            if _timestamp(when) > _timestamp(now)
            else now_dt + timedelta(seconds=1)
        )

        async def _callback(event_time: datetime) -> None:
            if not _auto_switch_is_ready(sensor):
                return
            # A timer can already be queued when the plan is replaced, or run
            # late. Only the latest plan at the actual execution time is valid.
            timeline, _ = get_mode_switch_timeline(sensor)
            desired_mode = get_planned_mode_for_time(sensor, dt_util.now(), timeline)
            if not desired_mode:
                return
            context = SwitchContext(
                reason_code=REASON_SCHEDULED_SWITCH,
                precedence_level=PrecedenceLevel.AUTO_SWITCH,
                precedence_name=PrecedenceLevel.AUTO_SWITCH.name,
                decision_source="auto_switch",
                details={"scheduled_time": event_time.isoformat()},
            )
            await ensure_current_mode(
                sensor,
                desired_mode,
                f"scheduled {event_time.isoformat()}",
                context=context,
            )

        unsub = async_track_point_in_time(
            sensor._hass, _callback, adjusted_when
        )  # pylint: disable=protected-access
        sensor._auto_switch_handles.append(unsub)  # pylint: disable=protected-access
        _LOGGER.info(
            "[AutoModeSwitch] Scheduled switch to %s at %s",
            mode,
            adjusted_when.isoformat(),
        )


def _coerce_datetime(value: datetime) -> datetime:
    """Normalize datetime-like values to real datetime for comparisons."""
    if isinstance(value, datetime):
        return datetime.fromtimestamp(value.timestamp(), tz=value.tzinfo)
    return value


def _timestamp(value: datetime) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    return 0.0
