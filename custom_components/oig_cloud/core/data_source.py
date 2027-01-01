from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..shared.cloud_contract import (
    EventName,
    build_producer_event,
    resolve_telemetry_device_id,
)
from .local_mapper import (
    PROXY_EVENTS_ENTITY_ID,
    PROXY_RESULT_ENTITY_ID,
    SETTINGS_APPLIED_EVENT,
    box_mode_from_event,
    iter_local_entities,
    normalize_proxy_entity_id,
)

_LOGGER = logging.getLogger(__name__)

DATA_SOURCE_CLOUD_ONLY = "cloud_only"
DATA_SOURCE_HYBRID = "hybrid"
DATA_SOURCE_LOCAL_ONLY = "local_only"

DEFAULT_DATA_SOURCE_MODE = DATA_SOURCE_CLOUD_ONLY
DEFAULT_PROXY_STALE_MINUTES = 10
DEFAULT_LOCAL_EVENT_DEBOUNCE_MS = 300
DEFAULT_LOCAL_PAYLOAD_PUBLISH_INTERVAL_S = 5.0

# Fired on hass.bus when effective data source changes for a config entry.
# Payload: {"entry_id": str, "configured_mode": str, "effective_mode": str, "local_available": bool, "reason": str}
EVENT_DATA_SOURCE_CHANGED = "oig_cloud_data_source_changed"

PROXY_LAST_DATA_ENTITY_ID = "sensor.oig_local_oig_proxy_proxy_status_last_data"
# How long after the box acknowledged a mode its "SetAsReq End" may follow.
# Measured 2026-11-13: ack 13:30:11, SetAsReq End 13:30:55 (logged), received
# by HA at 13:31:59 because the box flushes its events in a backlog.
_MODE_APPLY_WINDOW_S = 300
PROXY_BOX_ID_ENTITY_ID = "sensor.oig_local_oig_proxy_proxy_status_box_device_id"

_async_track_state_change_event: Optional[Callable[..., Any]] = None
_async_track_time_interval: Optional[Callable[..., Any]] = None

try:
    from homeassistant.helpers.event import (
        async_track_state_change_event as _async_track_state_change_event_import,
    )
    _async_track_state_change_event = _async_track_state_change_event_import
except Exception:  # pragma: no cover
    pass

try:
    from homeassistant.helpers.event import (
        async_track_time_interval as _async_track_time_interval_import,
    )
    _async_track_time_interval = _async_track_time_interval_import
except Exception:  # pragma: no cover
    pass


@dataclass(slots=True)
class DataSourceState:
    configured_mode: str
    effective_mode: str
    local_available: bool
    last_local_data: Optional[datetime]
    reason: str


def get_data_source_state(hass: HomeAssistant, entry_id: str) -> DataSourceState:
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
    state = entry_data.get("data_source_state")
    if isinstance(state, DataSourceState):
        return state
    # Fallback for early startup
    return DataSourceState(
        configured_mode=DEFAULT_DATA_SOURCE_MODE,
        effective_mode=DEFAULT_DATA_SOURCE_MODE,
        local_available=False,
        last_local_data=None,
        reason="not_initialized",
    )


def get_effective_mode(hass: HomeAssistant, entry_id: str) -> str:
    return get_data_source_state(hass, entry_id).effective_mode


def get_configured_mode(entry: ConfigEntry) -> str:
    mode = entry.options.get("data_source_mode", DEFAULT_DATA_SOURCE_MODE)
    if mode == DATA_SOURCE_HYBRID:
        _LOGGER.debug(
            "Data source mode 'hybrid' mapped to 'local_only' for compatibility"
        )
        return DATA_SOURCE_LOCAL_ONLY
    return mode


def get_proxy_stale_minutes(entry: ConfigEntry) -> int:
    try:
        return int(
            entry.options.get("local_proxy_stale_minutes", DEFAULT_PROXY_STALE_MINUTES)
        )
    except Exception:
        return DEFAULT_PROXY_STALE_MINUTES


def get_local_event_debounce_ms(entry: ConfigEntry) -> int:
    try:
        return int(
            entry.options.get(
                "local_event_debounce_ms", DEFAULT_LOCAL_EVENT_DEBOUNCE_MS
            )
        )
    except Exception:
        return DEFAULT_LOCAL_EVENT_DEBOUNCE_MS


def _get_proxy_state(hass: HomeAssistant) -> tuple[Any, Optional[datetime]]:
    proxy_state = hass.states.get(PROXY_LAST_DATA_ENTITY_ID)
    proxy_last_dt = _parse_dt(proxy_state.state if proxy_state else None)
    if proxy_state and proxy_last_dt is None:
        _LOGGER.debug(
            "Proxy health parse failed for value=%s, attributes=%s",
            proxy_state.state,
            proxy_state.attributes,
        )
    return proxy_state, proxy_last_dt


def _get_proxy_entity_timestamp(proxy_state: Any) -> Optional[datetime]:
    if proxy_state is None:
        return None
    try:
        dt = proxy_state.last_updated or proxy_state.last_changed
        if dt is None:
            return None
        return dt_util.as_utc(dt) if dt.tzinfo else dt.replace(tzinfo=dt_util.UTC)
    except Exception:
        return None


def _get_expected_box_id(entry: ConfigEntry) -> Optional[str]:
    try:
        return _coerce_box_id(entry.options.get("box_id"))
    except Exception:
        return None


def _get_proxy_box_id(hass: HomeAssistant) -> Optional[str]:
    proxy_box_state = hass.states.get(PROXY_BOX_ID_ENTITY_ID)
    return _coerce_box_id(proxy_box_state.state if proxy_box_state else None)


def _determine_local_entities_dt(
    hass: HomeAssistant,
    box_id_for_scan: Optional[str],
    last_local_entity_update: Optional[datetime] = None,
) -> Optional[datetime]:
    if last_local_entity_update is not None:
        return last_local_entity_update
    if not box_id_for_scan:
        return None
    return _get_latest_local_entity_update(hass, box_id_for_scan)


def _parse_dt(value: Any) -> Optional[datetime]:
    if value in (None, "", "unknown", "unavailable"):
        return None
    if isinstance(value, (int, float)):
        return _parse_timestamp(value)
    if isinstance(value, datetime):
        return _normalize_datetime(value)
    if isinstance(value, str):
        return _parse_datetime_str(value)
    return None


def _parse_timestamp(value: float | int) -> Optional[datetime]:
    try:
        ts = float(value)
    except (TypeError, ValueError):  # pragma: no cover
        return None  # pragma: no cover
    if ts > 1_000_000_000_000:  # ms epoch
        ts = ts / 1000.0
    try:
        return datetime.fromtimestamp(ts, tz=dt_util.UTC)
    except Exception:
        return None


def _normalize_datetime(value: datetime) -> datetime:
    return dt_util.as_utc(value) if value.tzinfo else value.replace(tzinfo=dt_util.UTC)


def _parse_datetime_str(value: str) -> Optional[datetime]:
    value = value.strip()
    if value.isdigit():
        try:
            return _parse_timestamp(float(value))
        except Exception as err:  # pragma: no cover
            _LOGGER.debug(
                "Failed to parse numeric timestamp '%s': %s", value, err
            )  # pragma: no cover
            return None  # pragma: no cover
    dt = dt_util.parse_datetime(value)
    if dt is None:
        try:
            dt = datetime.fromisoformat(value)
        except Exception:
            return None
    if dt.tzinfo is None:
        # Proxy často posílá lokální čas bez timezone → interpretuj jako lokální TZ HA, ne UTC.
        dt = dt.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return dt_util.as_utc(dt)


def _coerce_box_id(value: Any) -> Optional[str]:
    if value in (None, "", "unknown", "unavailable"):
        return None
    if isinstance(value, int):
        return _coerce_box_id_int(value)
    if isinstance(value, float):
        return _coerce_box_id_float(value)
    if isinstance(value, str):
        return _coerce_box_id_str(value)
    return None


def _coerce_box_id_int(value: int) -> Optional[str]:
    return str(value) if value > 0 else None


def _coerce_box_id_float(value: float) -> Optional[str]:
    try:
        as_int = int(value)
        return str(as_int) if as_int > 0 else None
    except Exception:
        return None


def _coerce_box_id_str(value: str) -> Optional[str]:
    s = value.strip()
    if s and re.match(r"^\w+$", s):
        return s
    try:
        m = re.search(r"(\d{6,})", s)
    except Exception:
        return None
    return m.group(1) if m else None


def _get_latest_local_entity_update(
    hass: HomeAssistant, box_id: str
) -> Optional[datetime]:
    """Return the most recent update timestamp among local telemetry entities for a box."""
    if not (isinstance(box_id, str) and re.match(r"^\w+$", box_id)):
        return None
    try:
        latest: Optional[datetime] = None
        for st in iter_local_entities(hass, box_id):
            dt_utc = _extract_state_timestamp(st)
            if dt_utc is None:
                continue
            latest = dt_utc if latest is None else max(latest, dt_utc)
        return latest
    except Exception:
        return None


def _extract_state_timestamp(state: Any) -> Optional[datetime]:
    if state.state in (None, "", "unknown", "unavailable"):
        return None
    dt = state.last_updated or state.last_changed
    if dt is None:
        return None
    return dt_util.as_utc(dt) if dt.tzinfo else dt.replace(tzinfo=dt_util.UTC)


def _pick_latest_source(
    proxy_last_dt: Optional[datetime],
    proxy_entity_dt: Optional[datetime],
    local_entities_dt: Optional[datetime],
) -> tuple[str, Optional[datetime]]:
    candidates: list[tuple[str, datetime]] = []
    if proxy_last_dt:
        candidates.append(("proxy_last_data", proxy_last_dt))
    if proxy_entity_dt:
        candidates.append(("proxy_entity_updated", proxy_entity_dt))
    if local_entities_dt:
        candidates.append(("local_entities", local_entities_dt))
    if not candidates:
        return "none", None
    source, last_dt = max(candidates, key=lambda item: item[1])
    return source, last_dt


def _evaluate_local_freshness(
    *,
    last_dt: Optional[datetime],
    now: datetime,
    stale_minutes: int,
    source: str,
) -> tuple[bool, str]:
    if not last_dt:
        return False, "local_missing"
    age = (now - last_dt).total_seconds()
    if age <= stale_minutes * 60:
        return True, f"local_ok_{source}"
    return False, f"local_stale_{int(age)}s_{source}"


def _validate_expected_box_id(
    *,
    local_available: bool,
    expected_box_id: Optional[str],
    proxy_box_id: Optional[str],
    local_entities_dt: Optional[datetime],
) -> tuple[bool, Optional[str]]:
    if not local_available or not expected_box_id:
        return local_available, None
    # Extra safety: if proxy reports a box_id, it must match the configured one.
    if proxy_box_id is None:
        # Proxy box id sensor missing/unparseable; allow only if we can confirm local entities
        # exist for the configured box id.
        if local_entities_dt is None:
            return False, "proxy_box_id_missing"
        return True, None
    if proxy_box_id != expected_box_id:
        return False, "proxy_box_id_mismatch"
    return True, None


def _effective_mode(configured: str, local_available: bool) -> str:
    if configured == DATA_SOURCE_CLOUD_ONLY:
        return DATA_SOURCE_CLOUD_ONLY
    return configured if local_available else DATA_SOURCE_CLOUD_ONLY


def _evaluate_local_state(
    *,
    configured: str,
    expected_box_id: Optional[str],
    proxy_box_id: Optional[str],
    proxy_last_dt: Optional[datetime],
    proxy_entity_dt: Optional[datetime],
    local_entities_dt: Optional[datetime],
    now: datetime,
    stale_minutes: int,
) -> tuple[bool, Optional[datetime], str, str]:
    source, last_dt = _pick_latest_source(
        proxy_last_dt, proxy_entity_dt, local_entities_dt
    )
    local_available, reason = _evaluate_local_freshness(
        last_dt=last_dt,
        now=now,
        stale_minutes=stale_minutes,
        source=source,
    )
    local_available, override_reason = _validate_expected_box_id(
        local_available=local_available,
        expected_box_id=expected_box_id,
        proxy_box_id=proxy_box_id,
        local_entities_dt=local_entities_dt,
    )
    if override_reason:
        reason = override_reason
    effective = _effective_mode(configured, local_available)
    return local_available, last_dt, reason, effective


def init_data_source_state(hass: HomeAssistant, entry: ConfigEntry) -> DataSourceState:
    """Initialize (or refresh) data source state early during setup.

    This allows coordinators to respect local/hybrid mode before the controller is started.
    """
    configured = get_configured_mode(entry)
    stale_minutes = get_proxy_stale_minutes(entry)
    expected_box_id = _get_expected_box_id(entry)

    proxy_state, proxy_last_dt = _get_proxy_state(hass)
    proxy_entity_dt = _get_proxy_entity_timestamp(proxy_state)
    proxy_box_id = _get_proxy_box_id(hass)

    box_id_for_scan = expected_box_id or proxy_box_id
    local_entities_dt = _determine_local_entities_dt(hass, box_id_for_scan)

    now = dt_util.utcnow()
    local_available, last_dt, reason, effective = _evaluate_local_state(
        configured=configured,
        expected_box_id=expected_box_id,
        proxy_box_id=proxy_box_id,
        proxy_last_dt=proxy_last_dt,
        proxy_entity_dt=proxy_entity_dt,
        local_entities_dt=local_entities_dt,
        now=now,
        stale_minutes=stale_minutes,
    )

    state = DataSourceState(
        configured_mode=configured,
        effective_mode=effective,
        local_available=local_available,
        last_local_data=last_dt,
        reason=reason,
    )
    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})[
        "data_source_state"
    ] = state
    return state


def _is_own_proxy_entity(hass: HomeAssistant, entry: ConfigEntry, entity_id: str) -> bool:
    """Whether the entity carries local telemetry of this entry's box."""
    # If box_id isn't configured yet, fall back to proxy-reported box_id (if available).
    box_id = _get_expected_box_id(entry) or _get_proxy_box_id(hass)
    if box_id is None:
        return False
    # Use normalize_proxy_entity_id as the sole gate — it handles both the
    # current "oig_local_" prefix and the legacy "<device_id>_" format.
    return normalize_proxy_entity_id(entity_id, box_id) is not None


class DataSourceController:
    """Controls effective data source mode based on local proxy health."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Any,
        telemetry_store: Optional[Any] = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.telemetry_store = telemetry_store

        self._unsubs: list[Callable[[], None]] = []
        self._last_local_entity_update: Optional[datetime] = None
        self._pending_local_entities: set[str] = set()
        # The box's last acknowledged mode setting and when (monotonic).
        self._mode_ack: Optional[int] = None
        self._mode_ack_at = 0.0
        self._pending_snapshot_publish = False
        self._snapshot_publish_handle: Optional[Any] = None
        self._last_snapshot_publish_monotonic: Optional[float] = None
        self._previous_effective_mode: Optional[str] = None
        # Incident classification needs a *settled* baseline to compare against.
        # During Home Assistant startup the local proxy's entities may not be
        # registered yet, so setup seeds effective_mode=cloud_only and the mode
        # flips to local_only as soon as the proxy appears. That flip is a
        # startup artifact, not an operational transition: reporting it emits a
        # false incident, logs a WARNING on every restart, and consumes the
        # cloud->local dedupe slot that the genuine later recovery needs.
        self._incident_baseline_armed = False
        self._first_evaluation_utc: Optional[datetime] = None
        self._debouncer = Debouncer(
            hass,
            _LOGGER,
            cooldown=get_local_event_debounce_ms(entry) / 1000,
            immediate=False,
            function=self._handle_local_event,
        )

    async def async_start(self) -> None:
        await asyncio.sleep(0)
        self._update_state(force=True)

        # Seed coordinator payload from existing local states (only in configured local/hybrid mode).
        try:
            if (
                get_configured_mode(self.entry) != DATA_SOURCE_CLOUD_ONLY
                and self.telemetry_store
            ):
                state = get_data_source_state(self.hass, self.entry.entry_id)
                did_seed = self.telemetry_store.seed_from_existing_local_states()
                if (
                    did_seed
                    and not self._should_block_local_snapshot_publish(state)
                    and getattr(
                        self.coordinator, "async_set_updated_data", None
                    )
                ):
                    snap = self.telemetry_store.get_snapshot()
                    self.coordinator.async_set_updated_data(snap.payload)
        except Exception as err:
            _LOGGER.debug("Failed to seed local telemetry snapshot: %s", err)

        # Watch proxy last_data changes
        if _async_track_state_change_event is not None:
            self._unsubs.append(
                _async_track_state_change_event(
                    self.hass, [PROXY_LAST_DATA_ENTITY_ID], self._on_proxy_change
                )
            )
        else:
            # Compatibility for older/stubbed HA helpers used in unit tests.
            @callback
            def _on_state_changed(event: Any) -> None:
                if event.data.get("entity_id") == PROXY_LAST_DATA_ENTITY_ID:
                    self._on_proxy_change(event)

            self._unsubs.append(
                self.hass.bus.async_listen("state_changed", _on_state_changed)
            )

        # Periodic HC: detect stale even without state changes
        if _async_track_time_interval is not None:
            self._unsubs.append(
                _async_track_time_interval(
                    self.hass, self._on_periodic, timedelta(minutes=1)
                )
            )

        # Local telemetry events (5s updates) – just poke coordinator listeners.
        # M14: only register the global state_changed listener when local
        # telemetry can actually be consumed. In cloud-only mode the handler
        # returns immediately, so subscribing to every entity's state change is
        # pure overhead. An options change to the data-source mode reloads the
        # entry, which restarts this controller and re-evaluates the gate.
        if get_configured_mode(self.entry) != DATA_SOURCE_CLOUD_ONLY:
            self._unsubs.append(
                self.hass.bus.async_listen(
                    "state_changed", self._on_any_state_change
                )
            )

        _LOGGER.info(
            "DataSourceController started: mode=%s stale=%smin",
            get_configured_mode(self.entry),
            get_proxy_stale_minutes(self.entry),
        )

    async def async_stop(self) -> None:
        await asyncio.sleep(0)
        if self._snapshot_publish_handle is not None:
            try:
                self._snapshot_publish_handle.cancel()
            except Exception as err:
                _LOGGER.debug("Failed to cancel snapshot publish handle: %s", err)
            self._snapshot_publish_handle = None
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception as err:
                _LOGGER.debug("Failed to unsubscribe data source listener: %s", err)
        self._unsubs.clear()

    @callback
    def _on_proxy_change(self, _event: Any) -> None:
        self._refresh_mode()

    @callback
    def _on_periodic(self, _now: Any) -> None:
        self._refresh_mode()

    @callback
    def _refresh_mode(self) -> None:
        _, mode_changed = self._update_state()
        if mode_changed:
            self._on_effective_mode_changed()

    @callback
    def _on_any_state_change(self, event: Any) -> None:
        # Ignore local events unless user configured local/hybrid mode.
        if get_configured_mode(self.entry) == DATA_SOURCE_CLOUD_ONLY:
            return

        # Ignore local events while effective mode is cloud fallback (no mixing).
        try:
            state = get_data_source_state(self.hass, self.entry.entry_id)
            if state.effective_mode == DATA_SOURCE_CLOUD_ONLY:
                return
        except Exception as err:
            _LOGGER.debug("Failed to read data source state: %s", err)

        entity_id = event.data.get("entity_id")
        if not isinstance(entity_id, str):
            return

        if entity_id == PROXY_EVENTS_ENTITY_ID:
            self._on_box_event(event)
            return
        if entity_id == PROXY_RESULT_ENTITY_ID:
            self._on_proxy_result(event)
            return

        if not _is_own_proxy_entity(self.hass, self.entry, entity_id):
            return

        # Remember the latest local telemetry activity timestamp.
        try:
            self._last_local_entity_update = dt_util.as_utc(event.time_fired)
        except Exception:
            self._last_local_entity_update = dt_util.utcnow()

        # Track changed entities and apply mapping to coordinator payload (debounced).
        self._pending_local_entities.add(entity_id)
        self._schedule_debounced_poke()

    @callback
    def _on_box_event(self, event: Any) -> None:
        """Take the box mode from its mode event at once.

        Handled here, not in the debounced batch, because the batch reads the
        entity's current state and the next event can replace it within the
        debounce window.
        """
        if not self.telemetry_store:
            return
        new_state = event.data.get("new_state")
        text = getattr(new_state, "state", None)
        mode = box_mode_from_event(text)
        if mode is not None:
            self._mode_ack = None  # the box named its mode itself
            if self.telemetry_store.apply_box_mode(mode):
                _LOGGER.info("Box mode %s from box event %r", mode, text)
                self._schedule_snapshot_publish()
            return
        if isinstance(text, str) and text.strip().startswith(SETTINGS_APPLIED_EVENT):
            self._apply_acknowledged_mode()

    @callback
    def _on_proxy_result(self, event: Any) -> None:
        """Remember the box's last acknowledged mode setting (local or cloud)."""
        new_state = event.data.get("new_state")
        attrs = getattr(new_state, "attributes", None) or {}
        if (
            attrs.get("result") != "ack"
            or attrs.get("table") != "tbl_box_prms"
            or str(attrs.get("key", "")).upper() != "MODE"
        ):
            return
        try:
            mode = int(float(str(attrs.get("value"))))
        except (TypeError, ValueError):
            return
        if 0 <= mode <= 5:
            self._mode_ack = mode
            self._mode_ack_at = time.monotonic()

    @callback
    def _apply_acknowledged_mode(self) -> None:
        """The box finished applying settings after acknowledging a mode: it runs it.

        Only the first "SetAsReq End" after the acknowledgement counts, and only
        within a few minutes of it.
        """
        mode: Optional[int] = getattr(self, "_mode_ack", None)
        self._mode_ack = None
        if mode is None or not self.telemetry_store:
            return
        if time.monotonic() - getattr(self, "_mode_ack_at", 0.0) > _MODE_APPLY_WINDOW_S:
            return
        if self.telemetry_store.apply_box_mode(mode):
            _LOGGER.info("Box mode %s: acknowledged and applied (SetAsReq End)", mode)
            self._schedule_snapshot_publish()

    @callback
    def _schedule_debounced_poke(self) -> None:
        try:
            self.hass.async_create_task(self._debouncer.async_call())
        except Exception as err:
            _LOGGER.debug("Failed to schedule local telemetry debounce: %s", err)

    async def _handle_local_event(self) -> None:
        """Debounced handler for local telemetry changes.

        - Updates DataSourceState (may switch effective mode)
        - Applies local mapping into coordinator.data (cloud-shaped payload)
        """
        await asyncio.sleep(0)
        try:
            _, mode_changed = self._update_state()
            if mode_changed:
                self._on_effective_mode_changed()
            # Only apply local mapping when effective mode is local.
            state = get_data_source_state(self.hass, self.entry.entry_id)
            if state.effective_mode != DATA_SOURCE_CLOUD_ONLY and self.telemetry_store:
                pending = list(self._pending_local_entities)
                self._pending_local_entities.clear()
                if pending:
                    changed = self.telemetry_store.apply_local_events(pending)
                    if changed:
                        self._schedule_snapshot_publish()
        except Exception as err:
            _LOGGER.debug("Failed to handle local telemetry event: %s", err)

    @callback
    def _schedule_snapshot_publish(self) -> None:
        if not (
            self.telemetry_store
            and self.coordinator
            and getattr(self.coordinator, "async_set_updated_data", None)
        ):
            return

        self._pending_snapshot_publish = True

        now = self._monotonic_time()
        last = self._last_snapshot_publish_monotonic
        if last is None or (now - last) >= DEFAULT_LOCAL_PAYLOAD_PUBLISH_INTERVAL_S:
            self._publish_pending_snapshot()
            return

        if self._snapshot_publish_handle is not None:
            return

        delay = max(0.0, DEFAULT_LOCAL_PAYLOAD_PUBLISH_INTERVAL_S - (now - last))
        loop = getattr(self.hass, "loop", None)
        if loop is None or not hasattr(loop, "call_later"):
            self._publish_pending_snapshot()
            return

        self._snapshot_publish_handle = loop.call_later(
            delay, self._publish_pending_snapshot
        )

    @callback
    def _publish_pending_snapshot(self) -> None:
        self._snapshot_publish_handle = None
        if not self._pending_snapshot_publish:
            return
        if not (
            self.telemetry_store
            and self.coordinator
            and getattr(self.coordinator, "async_set_updated_data", None)
        ):
            self._pending_snapshot_publish = False
            return

        try:
            state = get_data_source_state(self.hass, self.entry.entry_id)
            if self._should_block_local_snapshot_publish(state):
                self._pending_snapshot_publish = False
                return
        except Exception as err:
            _LOGGER.debug("Failed to re-check data source state before publish: %s", err)

        self._pending_snapshot_publish = False
        self._last_snapshot_publish_monotonic = self._monotonic_time()
        snap = self.telemetry_store.get_snapshot()
        self.coordinator.async_set_updated_data(snap.payload)

    def _monotonic_time(self) -> float:
        loop = getattr(self.hass, "loop", None)
        if loop is not None and hasattr(loop, "time"):
            try:
                return float(loop.time())
            except Exception:
                pass
        return time.monotonic()

    def _should_block_local_snapshot_publish(self, state: DataSourceState) -> bool:
        configured_mode = get_configured_mode(self.entry)
        if configured_mode == DATA_SOURCE_CLOUD_ONLY:
            return True
        return state.effective_mode == DATA_SOURCE_CLOUD_ONLY

    @callback
    def _update_state(self, force: bool = False) -> tuple[bool, bool]:
        entry_id = self.entry.entry_id
        entry_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {})
        previous_state = entry_data.get("data_source_state")
        had_previous_state = isinstance(previous_state, DataSourceState)
        configured = get_configured_mode(self.entry)
        stale_minutes = get_proxy_stale_minutes(self.entry)

        proxy_state, proxy_last_dt = _get_proxy_state(self.hass)
        if proxy_state is None:
            _LOGGER.debug("Proxy health entity not found")
        proxy_entity_dt = _get_proxy_entity_timestamp(proxy_state)
        now = dt_util.utcnow()

        if self._first_evaluation_utc is None:
            self._first_evaluation_utc = now
        # Readiness is bounded. Arming on the elapsed window happens *before*
        # this evaluation is classified, because the window passing is not
        # caused by this evaluation: a proxy that finally shows up long after
        # startup is a genuine recovery and must be reported.
        if not self._incident_baseline_armed and self._readiness_window_elapsed(now):
            self._incident_baseline_armed = True

        expected_box_id = _get_expected_box_id(self.entry)
        proxy_box_id = _get_proxy_box_id(self.hass)

        box_id_for_scan = expected_box_id or proxy_box_id
        local_entities_dt = _determine_local_entities_dt(
            self.hass, box_id_for_scan, self._last_local_entity_update
        )

        local_available, last_dt, reason, effective = _evaluate_local_state(
            configured=configured,
            expected_box_id=expected_box_id,
            proxy_box_id=proxy_box_id,
            proxy_last_dt=proxy_last_dt,
            proxy_entity_dt=proxy_entity_dt,
            local_entities_dt=local_entities_dt,
            now=now,
            stale_minutes=stale_minutes,
        )

        prev = (
            previous_state
            if had_previous_state
            else get_data_source_state(self.hass, entry_id)
        )
        changed = force or (
            prev.configured_mode != configured
            or prev.effective_mode != effective
            or prev.local_available != local_available
            or prev.last_local_data != last_dt
        )
        mode_changed = force or (
            prev.configured_mode != configured
            or prev.effective_mode != effective
            or prev.local_available != local_available
        )

        if changed:
            # ``None`` means "no settled baseline yet"; the transition table in
            # _on_effective_mode_changed matches no pair, so the startup
            # artifact is neither reported nor deduped away.
            self._previous_effective_mode = (
                prev.effective_mode
                if (had_previous_state and self._incident_baseline_armed)
                else None
            )
            new_state = DataSourceState(
                configured_mode=configured,
                effective_mode=effective,
                local_available=local_available,
                last_local_data=last_dt,
                reason=reason,
            )
            entry_data["data_source_state"] = new_state

        # Arm *after* classifying: a cloud-only entry never waits for a proxy,
        # and the first successful local reading is the settle point itself, so
        # the evaluation that produced it must not be read as a transition.
        if not self._incident_baseline_armed and (
            configured == DATA_SOURCE_CLOUD_ONLY or local_available
        ):
            self._incident_baseline_armed = True

        return changed, mode_changed

    def _readiness_window_elapsed(self, now: datetime) -> bool:
        """Has the bounded startup-readiness window passed with no local data?

        Reuses the operator's ``local_proxy_stale_minutes`` option rather than
        introducing another tunable: it already expresses how long a healthy
        proxy may stay silent, so it is exactly how long a healthy proxy may
        take to first appear.
        """
        started = self._first_evaluation_utc
        if started is None:
            return False
        return (now - started).total_seconds() >= get_proxy_stale_minutes(
            self.entry
        ) * 60

    @callback
    def _on_effective_mode_changed(self) -> None:
        state = get_data_source_state(self.hass, self.entry.entry_id)
        previous_effective_mode = self._previous_effective_mode
        self._previous_effective_mode = state.effective_mode
        _LOGGER.info(
            "Data source mode switch: configured=%s effective=%s local_ok=%s (%s)",
            state.configured_mode,
            state.effective_mode,
            state.local_available,
            state.reason,
        )

        # Notify entities so UI can re-render immediately (per-entity listeners).
        try:
            self.hass.bus.async_fire(
                EVENT_DATA_SOURCE_CHANGED,
                {
                    "entry_id": self.entry.entry_id,
                    "configured_mode": state.configured_mode,
                    "effective_mode": state.effective_mode,
                    "local_available": state.local_available,
                    "reason": state.reason,
                },
            )
        except Exception as err:
            _LOGGER.debug("Failed to fire data source change event: %s", err)

        transition = (previous_effective_mode, state.effective_mode)
        if transition == (DATA_SOURCE_CLOUD_ONLY, DATA_SOURCE_LOCAL_ONLY):
            self._schedule_fallback_incident(
                event_name=EventName.INCIDENT_FALLBACK_CLOUD_TO_LOCAL.value,
                previous_mode=DATA_SOURCE_CLOUD_ONLY,
                current_mode=DATA_SOURCE_LOCAL_ONLY,
            )
        elif transition == (DATA_SOURCE_LOCAL_ONLY, DATA_SOURCE_CLOUD_ONLY):
            self._schedule_fallback_incident(
                event_name=EventName.INCIDENT_FALLBACK_LOCAL_TO_CLOUD.value,
                previous_mode=DATA_SOURCE_LOCAL_ONLY,
                current_mode=DATA_SOURCE_CLOUD_ONLY,
            )

        if state.effective_mode == DATA_SOURCE_CLOUD_ONLY:
            # Ensure cloud data is fresh when falling back
            try:
                self.hass.async_create_task(self.coordinator.async_request_refresh())
            except Exception as err:
                _LOGGER.debug("Failed to schedule coordinator refresh: %s", err)

    @callback
    def _schedule_fallback_incident(
        self,
        *,
        event_name: str,
        previous_mode: str,
        current_mode: str,
    ) -> None:
        try:
            self.hass.async_create_task(
                self._async_emit_fallback_incident(
                    event_name=event_name,
                    previous_mode=previous_mode,
                    current_mode=current_mode,
                )
            )
        except Exception as err:
            _LOGGER.debug("Failed to schedule fallback incident telemetry: %s", err)

    async def _async_emit_fallback_incident(
        self,
        *,
        event_name: str,
        previous_mode: str,
        current_mode: str,
    ) -> None:
        telemetry_state = self._get_telemetry_state()
        emitter = telemetry_state.get("emitter")
        if emitter is None or not hasattr(emitter, "emit_cloud_event"):
            return

        dedupe_state = telemetry_state.get("incident_dedupe")
        if not isinstance(dedupe_state, dict):
            dedupe_state = {}
            telemetry_state["incident_dedupe"] = dedupe_state

        if dedupe_state.get(event_name):
            return

        device_id = resolve_telemetry_device_id(self.entry)
        if device_id is None:
            return

        correlation_id = f"{self.entry.entry_id}:{event_name}"
        reset_event_name = self._paired_incident_event_name(event_name)
        dedupe_state[event_name] = True

        try:
            event = build_producer_event(
                event_name=event_name,
                occurred_at=dt_util.utcnow().isoformat(),
                device_id=device_id,
                install_id_hash=self._resolve_install_id_hash(),
                integration_version=self._resolve_integration_version(),
                run_id="na",
                correlation_id=correlation_id,
                diagnostics={
                    "detail_data_source_from": previous_mode,
                    "detail_data_source_to": current_mode,
                },
            )
            emitted = bool(await emitter.emit_cloud_event(event))
        except Exception as err:
            dedupe_state[event_name] = False
            _LOGGER.debug("Failed to emit data source fallback incident: %s", err)
            return

        if not emitted:
            dedupe_state[event_name] = False
            return

        dedupe_state[reset_event_name] = False
        if event_name == EventName.INCIDENT_FALLBACK_CLOUD_TO_LOCAL.value:
            _LOGGER.warning(
                "[OIG_CLOUD_WARNING][component=incident][corr=%s][run=na] Data source fallback emitted: %s -> %s",
                correlation_id,
                previous_mode,
                current_mode,
            )
        else:
            _LOGGER.info(
                "[OIG_CLOUD_INFO][component=incident][corr=%s][run=na] Data source recovery emitted: %s -> %s",
                correlation_id,
                previous_mode,
                current_mode,
            )

    def _get_telemetry_state(self) -> dict[str, Any]:
        entry_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(self.entry.entry_id, {})
        telemetry_state = entry_data.get("telemetry")
        if isinstance(telemetry_state, dict):
            return telemetry_state

        telemetry_state = {}
        entry_data["telemetry"] = telemetry_state
        return telemetry_state

    def _resolve_install_id_hash(self) -> str:
        core_uuid = str(self.hass.data.get("core.uuid", "")).strip()
        return hashlib.sha256(core_uuid.encode("utf-8")).hexdigest()

    def _resolve_integration_version(self) -> str:
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id, {})
        version = entry_data.get("integration_version")
        if isinstance(version, str) and version.strip():
            return version.strip()
        return "unknown"

    @staticmethod
    def _paired_incident_event_name(event_name: str) -> str:
        if event_name == EventName.INCIDENT_FALLBACK_CLOUD_TO_LOCAL.value:
            return EventName.INCIDENT_FALLBACK_LOCAL_TO_CLOUD.value
        return EventName.INCIDENT_FALLBACK_CLOUD_TO_LOCAL.value
