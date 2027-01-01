"""Služby pro integraci OIG Cloud."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, Dict, Iterable, List, Optional, cast

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    Context,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import VolSchemaType
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..control import proxy_control as pc
from ..core.box_mode_composite import build_app_value
from ..lib.oig_cloud_client.api.oig_cloud_api import OigCloudApi

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer


class _NoOpTracer:
    def start_as_current_span(self, *_args: Any, **_kwargs: Any) -> Any:
        return nullcontext()


def _get_service_tracer() -> Tracer | _NoOpTracer:
    try:
        from opentelemetry.trace import get_tracer
    except ImportError:
        return _NoOpTracer()
    return get_tracer(__name__)


ATTR_CONFIG_ENTRY_ID = "entry_id"

_LOGGER = logging.getLogger(__name__)

OigResponse = dict[str, Any]
OigResponseHandler = Callable[[ServiceCall], Coroutine[Any, Any, OigResponse | None]]

HOME_1 = "Home 1"
HOME_2 = "Home 2"
HOME_3 = "Home 3"
HOME_UPS = "Home UPS"
HOME_5 = "Home 5"
HOME_6 = "Home 6"
HOME_MODE_LABELS = (HOME_1, HOME_2, HOME_3, HOME_UPS, HOME_5, HOME_6)
HOME_MODE_ALL_KEYS = (
    HOME_1, HOME_2, HOME_3, HOME_UPS, HOME_5, HOME_6,
    "home_1", "home_2", "home_3", "home_ups", "home_5", "home_6",
    "home1", "home2", "home3", "homeups", "home5", "home6",
)

GRID_OFF_LABEL = "Vypnuto / Off"
GRID_ON_LABEL = "Zapnuto / On"
GRID_LIMITED_LABEL = "S omezením / Limited"
GRID_DELIVERY_LABELS = (GRID_OFF_LABEL, GRID_ON_LABEL, GRID_LIMITED_LABEL)
# Canonical machine values for grid delivery (as sent by services.yaml/frontend)
GRID_DELIVERY_CANONICAL = ("off", "on", "limited")
# All accepted values (canonical + backward-compatible labels)
GRID_DELIVERY_ALL_KEYS = GRID_DELIVERY_CANONICAL + GRID_DELIVERY_LABELS

BOILER_CBB_LABEL = "CBB"
BOILER_MANUAL_LABEL = "Manual"
BOILER_MODE_LABELS = (BOILER_CBB_LABEL, BOILER_MANUAL_LABEL)
# Canonical machine values for boiler mode (as sent by services.yaml/frontend)
BOILER_MODE_CANONICAL = ("cbb", "manual")
# All accepted values (canonical + backward-compatible labels)
BOILER_MODE_ALL_KEYS = BOILER_MODE_CANONICAL + BOILER_MODE_LABELS

FORMAT_NO_CHARGE_LABEL = "Nenabíjet"
FORMAT_CHARGE_LABEL = "Nabíjet"
FORMAT_BATTERY_LABELS = (FORMAT_NO_CHARGE_LABEL, FORMAT_CHARGE_LABEL)
# Canonical machine values for formating mode (as sent by services.yaml/frontend)
FORMAT_BATTERY_CANONICAL = ("no_charge", "charge")
# All accepted values (canonical + backward-compatible labels)
FORMAT_BATTERY_ALL_KEYS = FORMAT_BATTERY_CANONICAL + FORMAT_BATTERY_LABELS
SHIELD_LOG_PREFIX = "[SHIELD]"

BASE_HOME_MODE_VALUES: Dict[str, str] = {
    HOME_1: "0",
    HOME_2: "1",
    HOME_3: "2",
    HOME_UPS: "3",
    "home_1": "0",
    "home_2": "1",
    "home_3": "2",
    "home_ups": "3",
    "home1": "0",
    "home2": "1",
    "home3": "2",
    "homeups": "3",
}

LEGACY_HOME_5_6_ALIASES = {
    HOME_5,
    HOME_6,
    "home_5",
    "home_6",
    "home5",
    "home6",
}

LEGACY_HOME_5_6_ERROR = (
    "Home 5 a Home 6 nejsou samostatné režimy. "
    "Use home_grid_v/home_grid_vi instead."
)


def _validate_box_mode(value: str) -> str:
    if value in LEGACY_HOME_5_6_ALIASES:
        raise vol.Invalid(LEGACY_HOME_5_6_ERROR)
    if value not in BASE_HOME_MODE_VALUES:
        raise vol.Invalid("Neplatný režim boxu.")
    return value


def _validate_box_mode_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    has_mode = data.get("mode") is not None
    has_charge = data.get("charge_current") is not None
    if all(data.get(key) is None for key in ("mode", "home_grid_v", "home_grid_vi", "charge_current")):
        raise vol.Invalid(
            "At least one of mode, home_grid_v, home_grid_vi or charge_current must be provided."
        )
    if has_charge and has_mode and BASE_HOME_MODE_VALUES.get(data["mode"]) != "3":
        raise vol.Invalid("charge_current jde nastavit jen s režimem Home UPS.")
    return data


def _validate_export_window(data: Dict[str, Any]) -> Dict[str, Any]:
    if (data.get("duration_minutes") is None) == (data.get("until") is None):
        raise vol.Invalid("Zadejte právě jedno z duration_minutes nebo until.")
    return data


def _extract_current_box_prm2_app(entry_data: Dict[str, Any]) -> Optional[int]:
    coordinator = entry_data.get("coordinator")
    coordinator_data = getattr(coordinator, "data", None)
    if not isinstance(coordinator_data, dict):
        return None

    direct_box_prm2 = coordinator_data.get("box_prm2")
    if isinstance(direct_box_prm2, dict):
        direct_value = direct_box_prm2.get("app")
        if isinstance(direct_value, int):
            return direct_value
        if isinstance(direct_value, str) and direct_value.isdigit():
            return int(direct_value)

    for device_data in coordinator_data.values():
        if not isinstance(device_data, dict):
            continue
        box_prm2 = device_data.get("box_prm2")
        if not isinstance(box_prm2, dict):
            continue
        value = box_prm2.get("app")
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)

    return None


SET_BOX_MODE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("device_id"): cv.string,
            vol.Optional("mode"): _validate_box_mode,
            vol.Optional("home_grid_v"): cv.boolean,
            vol.Optional("home_grid_vi"): cv.boolean,
            vol.Optional("charge_current"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Required("acknowledgement"): vol.In([True]),
        }
    ),
    _validate_box_mode_payload,
)
BATTERY_EXPORT_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("device_id"): cv.string,
            vol.Required("limit"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("duration_minutes"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("until"): cv.datetime,
            vol.Required("acknowledgement"): vol.In([True]),
            vol.Required("warning"): vol.In([True]),
        }
    ),
    _validate_export_window,
)
STOP_BATTERY_EXPORT_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Required("acknowledgement"): vol.In([True]),
    }
)
SET_GRID_DELIVERY_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        "mode": vol.Any(None, vol.In(GRID_DELIVERY_ALL_KEYS)),
        "limit": vol.Any(None, vol.Coerce(int)),
        vol.Required("acknowledgement"): vol.In([True]),
        vol.Required("warning"): vol.In([True]),
    }
)
SET_BOILER_MODE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("box_id"): cv.string,
        vol.Optional("device_id"): cv.string,
        vol.Required("mode"): vol.In(BOILER_MODE_ALL_KEYS),
        vol.Required("acknowledgement"): vol.In([True]),
    }
)
SET_FORMATING_MODE_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Required("mode"): vol.In(FORMAT_BATTERY_ALL_KEYS),
        vol.Required("acknowledgement"): vol.In([True]),
        "limit": vol.Any(None, vol.Coerce(int)),
    }
)


def _box_id_from_entry(
    hass: HomeAssistant, coordinator: Any, entry_id: str
) -> Optional[str]:
    try:
        entry = getattr(coordinator, "config_entry", None) or hass.config_entries.async_get_entry(
            entry_id
        )
        if not entry:
            return None
        val = (
            entry.options.get("box_id")
            or entry.data.get("box_id")
            or entry.data.get("inverter_sn")
        )
        if isinstance(val, str) and val.isdigit():
            return val
    except Exception:
        return None
    return None


def _box_id_from_coordinator(coordinator: Any) -> Optional[str]:
    try:
        data = getattr(coordinator, "data", None)
        if isinstance(data, dict) and data:
            return next((str(k) for k in data.keys() if str(k).isdigit()), None)
    except Exception:
        return None
    return None


def _strip_identifier_suffix(identifier_value: str) -> str:
    return identifier_value.replace("_shield", "").replace("_analytics", "")


def _extract_box_id_from_device(device: dr.DeviceEntry, device_id: str) -> Optional[str]:
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        identifier_value = identifier[1]
        box_id = _strip_identifier_suffix(identifier_value)
        if isinstance(box_id, str) and box_id.isdigit():
            _LOGGER.debug(
                "Found box_id %s from device %s (identifier: %s)",
                box_id,
                device_id,
                identifier_value,
            )
            return box_id
    return None


def _register_service_if_missing(
    hass: HomeAssistant,
    name: str,
    handler: OigResponseHandler,
    schema: vol.Schema,
    supports_response: SupportsResponse = SupportsResponse.NONE,
) -> bool:
    if hass.services.has_service(DOMAIN, name):
        return False
    hass.services.async_register(
        DOMAIN, name, handler, schema=schema, supports_response=supports_response
    )
    return True


def _get_entry_client(hass: HomeAssistant, entry: ConfigEntry) -> OigCloudApi:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    return coordinator.api


def _resolve_box_id_from_service(
    hass: HomeAssistant,
    entry: ConfigEntry,
    service_data: Dict[str, Any],
    service_name: str,
) -> Optional[str]:
    device_id: Optional[str] = service_data.get("device_id")
    box_id = get_box_id_from_device(hass, device_id, entry.entry_id)
    if not box_id:
        _LOGGER.error("Cannot determine box_id for %s", service_name)
        return None
    return box_id


def _resolve_boiler_box_id_from_service(
    hass: HomeAssistant,
    service_data: Dict[str, Any],
    service_name: str,
) -> str:
    """Strict boiler box resolver: canonical identity OR explicit device_id only.

    Raises ServiceValidationError deterministically. Never falls back to first entry/box.
    """
    call_entry_id = service_data.get(ATTR_CONFIG_ENTRY_ID)
    call_box_id = service_data.get("box_id")
    if call_entry_id and call_box_id:
        return _resolve_canonical_boiler_identity(
            hass, call_entry_id, call_box_id, service_name
        )

    device_id: Optional[str] = service_data.get("device_id")
    if device_id:
        box_id = _resolve_box_id_from_device_strict(hass, device_id)
        if box_id:
            return box_id
        raise ServiceValidationError(
            f"Device {device_id} not found or does not own a boiler box",
            translation_domain=DOMAIN,
            translation_key="boiler_device_not_found",
            translation_placeholders={"device_id": device_id},
        )

    return _resolve_single_loaded_boiler_box_id(hass, service_name)


def _raise_boiler_missing_identity(service_name: str) -> None:
    raise ServiceValidationError(
        f"Service {service_name} requires canonical entry_id + box_id or explicit device_id",
        translation_domain=DOMAIN,
        translation_key="boiler_missing_identity",
        translation_placeholders={"service": service_name},
    )


def _loaded_oig_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    from homeassistant.config_entries import ConfigEntryState

    manager = getattr(hass, "config_entries", None)
    async_entries = getattr(manager, "async_entries", None)
    if not callable(async_entries):
        return []
    try:
        entries = cast(Iterable[ConfigEntry], async_entries(DOMAIN))
    except TypeError:
        entries = cast(Iterable[ConfigEntry], async_entries())
    return [
        entry
        for entry in entries
        if getattr(entry, "domain", None) == DOMAIN
        and getattr(entry, "state", None) is ConfigEntryState.LOADED
    ]


def _add_candidate_box_id(candidates: set[str], value: Any) -> None:
    if isinstance(value, int):
        candidates.add(str(value))
    elif isinstance(value, str) and value.isdigit():
        candidates.add(value)


def _candidate_box_ids_for_entry(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    candidates: set[str] = set()
    for source in (getattr(entry, "options", {}), getattr(entry, "data", {})):
        if not isinstance(source, dict):
            continue
        _add_candidate_box_id(candidates, source.get("box_id"))
        _add_candidate_box_id(candidates, source.get("inverter_sn"))

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not isinstance(entry_data, dict):
        return candidates

    coordinator = entry_data.get("coordinator")
    _add_candidate_box_id(candidates, getattr(coordinator, "box_id", None))
    coordinator_data = getattr(coordinator, "data", None)
    if isinstance(coordinator_data, dict):
        for box_id in coordinator_data:
            _add_candidate_box_id(candidates, box_id)
    return candidates


def _resolve_single_loaded_boiler_box_id(
    hass: HomeAssistant, service_name: str
) -> str:
    """Resolve omitted boiler identity only when one loaded OIG box is unambiguous."""
    candidates: list[tuple[str, str]] = []
    for entry in _loaded_oig_entries(hass):
        for box_id in sorted(_candidate_box_ids_for_entry(hass, entry)):
            candidates.append((entry.entry_id, box_id))

    if len(candidates) != 1:
        _raise_boiler_missing_identity(service_name)

    entry_id, box_id = candidates[0]
    return _resolve_canonical_boiler_identity(hass, entry_id, box_id, service_name)


def _resolve_box_id_from_device_strict(
    hass: HomeAssistant, device_id: str
) -> Optional[str]:
    """Resolve box_id from device registry without any fallback.

    Returns box_id if the device exists and has a valid DOMAIN identifier.
    Returns None otherwise.
    """
    device_registry = dr.async_get(hass)
    device = device_registry.async_get(device_id)
    if not device:
        return None
    return _extract_box_id_from_device(device, device_id)


def _validate_box_ownership(hass: HomeAssistant, entry_id: str, box_id: str) -> bool:
    """Validate that box_id belongs to the given config entry.

    Checks entry options/data first, then coordinator.data keys.
    Returns True if valid, False otherwise. No fallback.
    """
    domain_data = hass.data.get(DOMAIN, {})
    entry_data = domain_data.get(entry_id)
    if not isinstance(entry_data, dict):
        return False

    entry = getattr(
        entry_data.get("coordinator"), "config_entry", None
    ) or hass.config_entries.async_get_entry(entry_id)
    if entry:
        configured = (
            entry.options.get("box_id")
            or entry.data.get("box_id")
            or entry.data.get("inverter_sn")
        )
        if isinstance(configured, str) and configured == box_id:
            return True

    coordinator = entry_data.get("coordinator")
    data = getattr(coordinator, "data", None)
    if isinstance(data, dict) and box_id in data:
        return True

    return False


def _resolve_canonical_boiler_identity(
    hass: HomeAssistant,
    entry_id: str,
    box_id: str,
    service_name: str,
) -> str:
    """Canonical resolver: validates entry_id + box_id pair deterministically.

    Raises ServiceValidationError on missing entry, mismatched domain,
    not-loaded entry, or box_id not owned by entry.
    """
    from homeassistant.config_entries import ConfigEntryState

    config_entry = hass.config_entries.async_get_entry(entry_id)
    if not config_entry:
        raise ServiceValidationError(
            f"Config entry {entry_id} not found for {service_name}",
            translation_domain=DOMAIN,
            translation_key="boiler_entry_not_found",
            translation_placeholders={"entry_id": entry_id, "service": service_name},
        )
    if config_entry.domain != DOMAIN:
        raise ServiceValidationError(
            f"Config entry {entry_id} does not belong to {DOMAIN}",
            translation_domain=DOMAIN,
            translation_key="boiler_entry_wrong_domain",
            translation_placeholders={"entry_id": entry_id, "domain": DOMAIN},
        )
    if config_entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            f"Config entry {entry_id} is not loaded",
            translation_domain=DOMAIN,
            translation_key="boiler_entry_not_loaded",
            translation_placeholders={"entry_id": entry_id},
        )
    if not _validate_box_ownership(hass, entry_id, box_id):
        raise ServiceValidationError(
            f"Box {box_id} is not owned by entry {entry_id}",
            translation_domain=DOMAIN,
            translation_key="boiler_box_not_owned",
            translation_placeholders={"box_id": box_id, "entry_id": entry_id},
        )
    return box_id


def _validate_grid_delivery_inputs(grid_mode: Optional[str], limit: Optional[int]) -> None:
    if (grid_mode is None and limit is None) or (
        grid_mode is not None and limit is not None
    ):
        raise vol.Invalid("Musí být nastaven právě jeden parametr (Režim nebo Limit)")
    if limit is not None and (limit > 9999 or limit < 1):
        raise vol.Invalid("Limit musí být v rozmezí 1–9999")


def _acknowledged(service_data: Dict[str, Any], service_name: str) -> bool:
    if service_data.get("acknowledgement", False):
        return True
    _LOGGER.error("Služba %s vyžaduje potvrzení (acknowledgement)", service_name)
    return False


def get_box_id_from_device(
    hass: HomeAssistant, device_id: Optional[str], entry_id: str
) -> Optional[str]:
    """
    Extrahuje box_id z device_id nebo vrátí první dostupný box_id.

    Args:
        hass: HomeAssistant instance
        device_id: ID zařízení z service call (může být None)
        entry_id: Config entry ID

    Returns:
        box_id (str) nebo None pokud nenalezen
    """
    coordinator = hass.data[DOMAIN][entry_id]["coordinator"]

    # Pokud není device_id, použij první dostupný box_id
    if not device_id:
        # Preferovat persistované box_id z config entry (funguje i v local_only režimu)
        if entry_box_id := _box_id_from_entry(hass, coordinator, entry_id):
            return entry_box_id

        # Fallback: numerický klíč v coordinator.data (cloud režim)
        if coord_box_id := _box_id_from_coordinator(coordinator):
            return coord_box_id

        _LOGGER.warning("No device_id provided and no box_id could be resolved")
        return None

    # Máme device_id, najdi odpovídající box_id
    device_registry = dr.async_get(hass)
    device = device_registry.async_get(device_id)

    if not device:
        _LOGGER.warning("Device %s not found in registry", device_id)
        return _box_id_from_entry(hass, coordinator, entry_id) or _box_id_from_coordinator(
            coordinator
        )

    # Extrahuj box_id z device identifiers
    # Identifiers mají formát: {(DOMAIN, identifier_value), ...}
    # identifier_value může být:
    #   - "<box_id>" (hlavní zařízení)
    #   - "<box_id>_shield" (shield)
    #   - "<box_id>_analytics" (analytics)
    if device_box_id := _extract_box_id_from_device(device, device_id):
        return device_box_id

    _LOGGER.warning("Could not extract box_id from device %s", device_id)
    return _box_id_from_entry(hass, coordinator, entry_id) or _box_id_from_coordinator(
        coordinator
    )


# Schema pro update solární předpovědi
SOLAR_FORECAST_UPDATE_SCHEMA = vol.Schema(
    {
        vol.Optional("entity_id"): cv.entity_ids,
    }
)
CHECK_BALANCING_SCHEMA = vol.Schema(
    {
        vol.Optional("box_id"): cv.string,
        vol.Optional("force"): cv.boolean,
    }
)

# Konstanty pro služby
MODES: Dict[str, str] = {
    "home_1": "0",
    "home_2": "1",
    "home_3": "2",
    "home_ups": "3",
    "home_5": "4",
    "home_6": "5",
    # Alternate slug variants (legacy docs)
    "home1": "0",
    "home2": "1",
    "home3": "2",
    "homeups": "3",
    "home5": "4",
    "home6": "5",
    # Backward-compatible labels (legacy automations)
    HOME_1: "0",
    HOME_2: "1",
    HOME_3: "2",
    HOME_UPS: "3",
    HOME_5: "4",
    HOME_6: "5",
}

GRID_DELIVERY = {
    "off": 0,
    "on": 1,
    "limited": 1,
    # Backward-compatible labels
    GRID_OFF_LABEL: 0,
    GRID_ON_LABEL: 1,
    GRID_LIMITED_LABEL: 1,
}
BOILER_MODE = {
    "cbb": 0,
    "manual": 1,
    # Backward-compatible labels
    BOILER_CBB_LABEL: 0,
    BOILER_MANUAL_LABEL: 1,
}
FORMAT_BATTERY = {
    "no_charge": 0,
    "charge": 1,
    # Backward-compatible labels
    FORMAT_NO_CHARGE_LABEL: 0,
    FORMAT_CHARGE_LABEL: 1,
}

tracer = _get_service_tracer()

# Storage key pro dashboard tiles
STORAGE_KEY_DASHBOARD_TILES = "oig_dashboard_tiles"
# Backup key: holds the last known-good (non-empty) config, written before
# every overwrite of STORAGE_KEY_DASHBOARD_TILES — recovers user tiles if a
# save ever wipes current (see Fix A: tiles wipe on module toggle).
STORAGE_KEY_DASHBOARD_TILES_BACKUP = "oig_dashboard_tiles_backup"


def _iter_entry_data(hass: HomeAssistant) -> Iterable[tuple[str, dict[str, Any]]]:
    for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
        if isinstance(entry_data, dict):
            yield entry_id, entry_data


def _get_entry_solar_sensors(entry_data: dict[str, Any]) -> list[Any]:
    sensors = entry_data.get("solar_forecast_sensors")
    if isinstance(sensors, list) and sensors:
        return sensors
    fallback = entry_data.get("solar_forecast")
    if fallback is not None and hasattr(fallback, "async_update"):
        return [fallback]
    coordinator = entry_data.get("coordinator")
    if coordinator is not None:
        coordinator_sensor = getattr(coordinator, "solar_forecast", None)
        if coordinator_sensor is not None:
            return [coordinator_sensor]
    return []


def _get_primary_solar_sensor(entry_data: dict[str, Any]) -> Optional[Any]:
    for sensor in _get_entry_solar_sensors(entry_data):
        if getattr(sensor, "_sensor_type", None) == "solar_forecast":
            return sensor
    sensors = _get_entry_solar_sensors(entry_data)
    return sensors[0] if sensors else None


async def _update_solar_forecast_for_entry(
    entry_id: str,
    entry_data: dict[str, Any],
    entity_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    sensors = _get_entry_solar_sensors(entry_data)
    if not sensors:
        _LOGGER.debug("Config entry %s nemá solar forecast senzory", entry_id)
        return {"entry_id": entry_id, "status": "no_sensors"}

    if entity_ids:
        sensor_entity_ids = {
            sensor.entity_id
            for sensor in sensors
            if hasattr(sensor, "entity_id")
        }
        if not sensor_entity_ids.intersection(entity_ids):
            return {"entry_id": entry_id, "status": "skipped"}

    solar_forecast = _get_primary_solar_sensor(entry_data)
    if not solar_forecast:
        return {"entry_id": entry_id, "status": "no_primary"}
    try:
        if hasattr(solar_forecast, "async_manual_update"):
            success = await solar_forecast.async_manual_update()
            if not success:
                return {
                    "entry_id": entry_id,
                    "status": "error",
                    "error": "manual_update_failed",
                }
        else:
            await solar_forecast.async_update()
        _LOGGER.info("Manuálně aktualizována solární předpověď pro %s", entry_id)
        return {
            "entry_id": entry_id,
            "status": "updated",
            "entity_id": getattr(solar_forecast, "entity_id", None),
        }
    except Exception as exc:
        _LOGGER.error("Chyba při aktualizaci solární předpovědi: %s", exc, exc_info=True)
        return {"entry_id": entry_id, "status": "error", "error": str(exc)}


def _register_service_definitions(
    hass: HomeAssistant,
    service_definitions: Iterable[
        tuple[str, OigResponseHandler, vol.Schema, SupportsResponse, str]
    ],
) -> None:
    for name, handler, schema, supports_response, log_message in service_definitions:
        if _register_service_if_missing(
            hass, name, handler, schema, supports_response=supports_response
        ):
            _LOGGER.debug(log_message)


def _log_prefix(prefix: str) -> str:
    return f"{prefix} " if prefix else ""


def _validate_box_mode_request(
    mode: Optional[str], mode_value: Optional[str], charge_current: Any
) -> None:
    if mode in LEGACY_HOME_5_6_ALIASES:
        raise vol.Invalid(LEGACY_HOME_5_6_ERROR)
    if mode is not None and mode_value is None:
        raise vol.Invalid("Neplatný režim boxu.")
    if mode_value is not None and charge_current is not None:
        # The box resets the charge current when it enters Home UPS, so the
        # current must follow a confirmed mode change. Only the shield's
        # ordered steps can guarantee that.
        raise pc.ProxyControlError(
            "Režim a nabíjecí proud v jednom kroku nejdou; použijte frontu shieldu."
        )


async def _write_box_mode(
    hass: HomeAssistant,
    entry: ConfigEntry,
    box_id: str,
    mode_value: str,
    service_data: Dict[str, Any],
) -> None:
    if pc.use_local_route(hass, entry, box_id, service_data):
        await pc.async_write(hass, box_id, pc.PARAM_BOX_MODE, pc.BOX_MODE_OPTIONS[mode_value], service_data)
        service_data[pc.ROUTE_KEY] = pc.ROUTE_LOCAL
        return
    await _get_entry_client(hass, entry).set_box_mode(mode_value)
    service_data[pc.ROUTE_KEY] = pc.ROUTE_CLOUD


async def _write_charge_current(
    hass: HomeAssistant,
    entry: ConfigEntry,
    box_id: str,
    charge_current: Any,
    service_data: Dict[str, Any],
) -> None:
    pc.require_local_route(hass, entry, "Nabíjecí proud")
    if not pc.box_mode_is_ups(hass, box_id):
        raise pc.ProxyControlError("Nabíjecí proud jde nastavit jen v režimu Home UPS.")
    amps = pc.validate_charge_current(hass, entry, box_id, charge_current)
    await pc.async_write(hass, box_id, pc.PARAM_CHARGE_CURRENT, amps, service_data)
    service_data[pc.ROUTE_KEY] = pc.ROUTE_LOCAL


async def _write_box_app_toggles(
    hass: HomeAssistant,
    entry: ConfigEntry,
    home_grid_v: Optional[bool],
    home_grid_vi: Optional[bool],
) -> None:
    entry_data = hass.data[DOMAIN][entry.entry_id]
    current_raw = _extract_current_box_prm2_app(entry_data)
    if current_raw is None:
        raise vol.Invalid("box_prm2.app state unknown")
    if current_raw == 4:
        raise vol.Invalid("Flexibilita mode is active")
    new_value = build_app_value(
        home_grid_v=home_grid_v,
        home_grid_vi=home_grid_vi,
        current_raw=current_raw,
    )
    await _get_entry_client(hass, entry).set_box_prm2_app(new_value)


async def _action_set_box_mode(
    hass: HomeAssistant,
    entry: ConfigEntry,
    service_data: Dict[str, Any],
    log_prefix: str,
) -> None:
    box_id = _resolve_box_id_from_service(hass, entry, service_data, "set_box_mode")
    if not box_id:
        return

    mode: Optional[str] = service_data.get("mode")
    mode_value: Optional[str] = BASE_HOME_MODE_VALUES.get(mode) if mode else None
    home_grid_v: Optional[bool] = service_data.get("home_grid_v")
    home_grid_vi: Optional[bool] = service_data.get("home_grid_vi")
    charge_current = service_data.get("charge_current")
    _LOGGER.info(
        "%sSetting box mode for device %s to %s (value: %s)",
        log_prefix,
        box_id,
        mode,
        mode_value,
    )
    _validate_box_mode_request(mode, mode_value, charge_current)
    if mode_value is not None:
        await _write_box_mode(hass, entry, box_id, mode_value, service_data)
    if charge_current is not None:
        await _write_charge_current(hass, entry, box_id, charge_current, service_data)
    if home_grid_v is not None or home_grid_vi is not None:
        await _write_box_app_toggles(hass, entry, home_grid_v, home_grid_vi)


async def _write_boiler_mode(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: Any,
    box_id: Any,
    mode_value: int,
    service_data: Dict[str, Any],
) -> None:
    if pc.use_local_route(hass, entry, box_id, service_data):
        await pc.async_write(hass, box_id, pc.PARAM_BOILER_MANUAL, bool(mode_value), service_data)
        service_data[pc.ROUTE_KEY] = pc.ROUTE_LOCAL
        return
    await client.set_boiler_mode(str(mode_value))
    service_data[pc.ROUTE_KEY] = pc.ROUTE_CLOUD


async def _action_set_boiler_mode(
    hass: HomeAssistant,
    entry: ConfigEntry,
    service_data: Dict[str, Any],
    log_prefix: str,
) -> None:
    client = _get_entry_client(hass, entry)
    box_id = _resolve_boiler_box_id_from_service(
        hass, service_data, "set_boiler_mode"
    )

    mode: Optional[str] = service_data.get("mode")
    mode_value: Optional[int] = BOILER_MODE.get(mode) if mode else None
    _LOGGER.info(
        "%sSetting boiler mode for device %s to %s (value: %s)",
        log_prefix,
        box_id,
        mode,
        mode_value,
    )
    if mode_value is None:
        raise vol.Invalid("Neplatný režim bojleru.")
    await _write_boiler_mode(hass, entry, client, box_id, mode_value, service_data)


async def _write_grid_delivery_mode(
    hass: HomeAssistant,
    client: Any,
    box_id: str,
    grid_mode: str,
    local: bool,
    service_data: Dict[str, Any],
) -> None:
    mode_value: Optional[int] = GRID_DELIVERY.get(grid_mode)
    if mode_value is None:
        raise vol.Invalid("Neplatný režim přetoků.")
    if local:
        await pc.async_write(hass, box_id, pc.PARAM_TO_GRID, bool(mode_value), service_data)
    else:
        await client.set_grid_delivery(mode_value)


async def _write_grid_delivery_limit(
    hass: HomeAssistant,
    client: Any,
    box_id: str,
    limit: int,
    local: bool,
    service_data: Dict[str, Any],
    enforce_limit_success: bool,
) -> None:
    if local:
        await pc.async_write(hass, box_id, pc.PARAM_EXPORT_LIMIT, int(limit), service_data)
        return
    success = await client.set_grid_delivery_limit(int(limit))
    if enforce_limit_success and not success:
        raise vol.Invalid("Limit se nepodařilo nastavit.")


async def _action_set_grid_delivery(
    hass: HomeAssistant,
    entry: ConfigEntry,
    service_data: Dict[str, Any],
    log_prefix: str,
    enforce_limit_success: bool,
) -> None:
    grid_mode: Optional[str] = service_data.get("mode")
    limit: Optional[int] = service_data.get("limit")
    _validate_grid_delivery_inputs(grid_mode, limit)

    client = _get_entry_client(hass, entry)
    box_id = _resolve_box_id_from_service(hass, entry, service_data, "set_grid_delivery")
    if not box_id:
        return

    _LOGGER.info(
        "%sSetting grid delivery for device %s: mode=%s, limit=%s",
        log_prefix,
        box_id,
        grid_mode,
        limit,
    )

    local = pc.use_local_route(hass, entry, box_id, service_data)
    service_data[pc.ROUTE_KEY] = pc.ROUTE_LOCAL if local else pc.ROUTE_CLOUD
    if grid_mode is not None:
        await _write_grid_delivery_mode(hass, client, box_id, grid_mode, local, service_data)
    if limit is not None:
        await _write_grid_delivery_limit(
            hass, client, box_id, limit, local, service_data, enforce_limit_success
        )


async def _action_set_formating_mode(
    hass: HomeAssistant,
    entry: ConfigEntry,
    service_data: Dict[str, Any],
    log_prefix: str,
) -> None:
    client = _get_entry_client(hass, entry)
    box_id = _resolve_box_id_from_service(hass, entry, service_data, "set_formating_mode")
    if not box_id:
        return

    mode: Optional[str] = service_data.get("mode")
    limit: Optional[int] = service_data.get("limit")
    _LOGGER.info(
        "%sSetting formating mode for device %s: mode=%s, limit=%s",
        log_prefix,
        box_id,
        mode,
        limit,
    )

    if not _acknowledged(service_data, "set_formating_mode"):
        return

    if limit is not None:
        await client.set_formating_mode(str(limit))
    else:
        mode_value: Optional[int] = FORMAT_BATTERY.get(mode) if mode else None
        if mode_value is not None:
            await client.set_formating_mode(str(mode_value))


def _export_manager(hass: HomeAssistant, entry: ConfigEntry) -> Any:
    manager = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("battery_export")
    if manager is None:
        raise pc.ProxyControlError("Prodej z baterie není připravený (chybí box_id).")
    return manager


def _local_datetime(value: Any) -> Any:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(value)


def _add_configured_ups_charge_current(
    hass: HomeAssistant, entry: ConfigEntry, data: Dict[str, Any]
) -> None:
    """Home UPS without an explicit current: add the configured one (also for the planner).

    The shield then writes it as a separate step after the box confirmed Home UPS.
    When it cannot be used (cloud route, unknown limit) the mode still switches.
    """
    if BASE_HOME_MODE_VALUES.get(data.get("mode") or "") != "3":
        return
    if not pc.control_enabled(entry):
        return
    box_id = _resolve_box_id_from_service(hass, entry, data, "set_box_mode")
    amps = pc.ups_charge_current(hass, entry, box_id)
    if amps:
        _LOGGER.info("Home UPS with the configured charge current %s A", amps)
        data["charge_current"] = amps


async def _precheck_set_box_mode(
    hass: HomeAssistant, entry: ConfigEntry, data: Dict[str, Any]
) -> None:
    await asyncio.sleep(0)
    if data.get("charge_current") is None:
        _add_configured_ups_charge_current(hass, entry, data)
        return
    box_id = _resolve_box_id_from_service(hass, entry, data, "set_box_mode")
    if not box_id:
        raise pc.ProxyControlError("Nelze určit box.")
    pc.require_local_route(hass, entry, "Nabíjecí proud")
    if data.get("mode") is None and not pc.box_mode_is_ups(hass, box_id):
        raise pc.ProxyControlError("Nabíjecí proud jde nastavit jen v režimu Home UPS.")
    data["charge_current"] = pc.validate_charge_current(
        hass, entry, box_id, data["charge_current"]
    )


async def _precheck_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, data: Dict[str, Any]
) -> None:
    box_id = _resolve_box_id_from_service(hass, entry, data, "battery_export")
    if not box_id:
        raise pc.ProxyControlError("Nelze určit box.")
    pc.require_local_route(hass, entry, "Prodej z baterie")
    manager = _export_manager(hass, entry)
    if manager.stop_in_progress:
        raise pc.ProxyControlError("Předchozí prodej se právě ukončuje, zkuste to po jeho dokončení.")
    if pc.read_proxy_state(hass, box_id, pc.PARAM_TO_GRID) != "on":
        raise pc.ProxyControlError("Dodávka do sítě je na boxu vypnutá.")
    if manager.soc_at_minimum():
        raise pc.ProxyControlError("Baterie je na minimu pro vybíjení.")
    restore = manager.restore_limit(pc.read_proxy_number(hass, box_id, pc.PARAM_EXPORT_LIMIT))
    cap = pc.export_limit_cap(entry, restore)
    if cap is None:
        raise pc.ProxyControlError("Nelze zjistit současný limit přetoků.")
    if int(data["limit"]) > cap:
        raise pc.ProxyControlError(
            f"Limit {int(data['limit'])} W je nad povoleným limitem {cap:.0f} W."
        )
    now = dt_util.utcnow()
    if data.get("until") is not None:
        until = _local_datetime(data["until"])
    else:
        until = now + timedelta(minutes=int(data["duration_minutes"]))
    if until <= now:
        raise pc.ProxyControlError("Konec prodeje musí být v budoucnosti.")
    data.pop("until", None)
    data.pop("duration_minutes", None)
    data["_until"] = until.isoformat()
    data["_restore_limit"] = restore
    # Arm before any write: whatever happens next, the export is stopped at the end.
    await manager.async_arm(until, restore)


async def _precheck_stop_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, data: Dict[str, Any]
) -> None:
    await asyncio.sleep(0)
    pc.require_local_route(hass, entry, "Ukončení prodeje", safety_stop=True)
    manager = _export_manager(hass, entry)
    lease = manager.lease
    data["_restore_limit"] = lease.get("restore_limit") if lease else None
    data["_lease_id"] = manager.lease_id


SERVICE_PRECHECKS: Dict[
    str, Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]]
] = {
    "set_box_mode": _precheck_set_box_mode,
    "battery_export": _precheck_battery_export,
    "stop_battery_export": _precheck_stop_battery_export,
}

EXPORT_START_STEPS = ("limit", "pv_off_on", "pv_on_on")
EXPORT_STOP_STEPS = ("pv_on_off", "pv_off_off", "finish")


async def _action_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any], log_prefix: str = ""
) -> None:
    box_id = _resolve_box_id_from_service(hass, entry, service_data, "battery_export")
    if not box_id:
        return
    step = service_data.get("_export_step")
    for current in [step] if step else EXPORT_START_STEPS:
        _LOGGER.info("%sBattery export step %s for %s", log_prefix, current, box_id)
        if current == "limit":
            await pc.async_write(hass, box_id, pc.PARAM_EXPORT_LIMIT, int(service_data["limit"]), service_data)
        elif current == "pv_off_on":
            await pc.async_write(hass, box_id, pc.PARAM_GRID_PV_OFF, True, service_data)
        elif current == "pv_on_on":
            await pc.async_write(hass, box_id, pc.PARAM_GRID_PV_ON, True, service_data)
    service_data[pc.ROUTE_KEY] = pc.ROUTE_LOCAL


async def _action_stop_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any], log_prefix: str = ""
) -> None:
    box_id = _resolve_box_id_from_service(hass, entry, service_data, "stop_battery_export")
    if not box_id:
        return
    step = service_data.get("_export_step")
    for current in [step] if step else EXPORT_STOP_STEPS:
        _LOGGER.info("%sBattery export stop step %s for %s", log_prefix, current, box_id)
        if current == "pv_on_off":
            await pc.async_write(hass, box_id, pc.PARAM_GRID_PV_ON, False, service_data)
        elif current == "pv_off_off":
            await pc.async_write(hass, box_id, pc.PARAM_GRID_PV_OFF, False, service_data)
        elif current == "finish":
            await _finish_battery_export(hass, entry, box_id, service_data)
    service_data[pc.ROUTE_KEY] = pc.ROUTE_LOCAL


async def _finish_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, box_id: str, service_data: Dict[str, Any]
) -> None:
    """Forget the export window only once the box reports both flags off."""
    manager = _export_manager(hass, entry)
    still_on = [
        key
        for key in (pc.PARAM_GRID_PV_ON, pc.PARAM_GRID_PV_OFF)
        if pc.read_proxy_state(hass, box_id, key) != "off"
    ]
    if still_on:
        manager.stop_failed()
        raise pc.ProxyControlError(
            f"Prodej se nepodařilo vypnout ({', '.join(still_on)}); zopakuji to."
        )
    restore = service_data.get("_restore_limit")
    if restore is not None:
        try:
            await pc.async_write(hass, box_id, pc.PARAM_EXPORT_LIMIT, int(float(restore)), service_data)
        except Exception:
            manager.stop_failed()
            raise
    await manager.async_clear(service_data.get("_lease_id"))


async def _shield_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    await _action_battery_export(hass, entry, service_data, _log_prefix(SHIELD_LOG_PREFIX))


async def _shield_stop_battery_export(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    await _action_stop_battery_export(hass, entry, service_data, _log_prefix(SHIELD_LOG_PREFIX))


async def _shield_set_box_mode(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    with tracer.start_as_current_span("async_set_box_mode"):
        await _action_set_box_mode(
            hass, entry, service_data, _log_prefix(SHIELD_LOG_PREFIX)
        )


async def _shield_set_grid_delivery(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    with tracer.start_as_current_span("async_set_grid_delivery"):
        await _action_set_grid_delivery(
            hass, entry, service_data, _log_prefix(SHIELD_LOG_PREFIX), True
        )


async def _shield_set_boiler_mode(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    with tracer.start_as_current_span("async_set_boiler_mode"):
        await _action_set_boiler_mode(
            hass, entry, service_data, _log_prefix(SHIELD_LOG_PREFIX)
        )


async def _shield_set_formating_mode(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    with tracer.start_as_current_span("async_set_formating_mode"):
        await _action_set_formating_mode(
            hass, entry, service_data, _log_prefix(SHIELD_LOG_PREFIX)
        )


async def _fallback_set_box_mode(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    await _action_set_box_mode(hass, entry, service_data, "")


async def _fallback_set_grid_delivery(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    await _action_set_grid_delivery(hass, entry, service_data, "", False)


async def _fallback_set_boiler_mode(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    await _action_set_boiler_mode(hass, entry, service_data, "")


async def _fallback_set_formating_mode(
    hass: HomeAssistant, entry: ConfigEntry, service_data: Dict[str, Any]
) -> None:
    await _action_set_formating_mode(hass, entry, service_data, "")


def _make_shield_action(
    hass: HomeAssistant,
    entry: ConfigEntry,
    action: Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]],
) -> Callable[[str, str, Dict[str, Any], bool, Optional[Context]], Coroutine[Any, Any, None]]:
    @callback
    async def handler(
        domain: str,
        service: str,
        service_data: Dict[str, Any],
        blocking: bool,
        context: Optional[Context],
    ) -> None:
        _ = domain, service, blocking, context
        await action(hass, entry, service_data)

    return handler


async def _no_precheck(
    _hass: HomeAssistant, _entry: ConfigEntry, _data: Dict[str, Any]
) -> None:
    """Precheck of the services that have none."""


def _with_precheck(
    service_name: str,
    action: Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]],
) -> Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]]:
    precheck = SERVICE_PRECHECKS.get(service_name, _no_precheck)

    async def checked_action(
        hass: HomeAssistant, entry: ConfigEntry, data: Dict[str, Any]
    ) -> None:
        await precheck(hass, entry, data)
        await action(hass, entry, data)

    return checked_action


def _wrap_with_shield(
    hass: HomeAssistant,
    entry: ConfigEntry,
    shield: Any,
    service_name: str,
    action: Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]],
) -> Callable[[ServiceCall], Coroutine[Any, Any, None]]:
    shield_handler = _make_shield_action(hass, entry, action)
    precheck = SERVICE_PRECHECKS.get(service_name, _no_precheck)

    async def wrapper(call: ServiceCall) -> None:
        data: Dict[str, Any] = dict(call.data)
        await precheck(hass, entry, data)
        await shield.intercept_service_call(
            DOMAIN,
            service_name,
            {"params": data},
            shield_handler,
            blocking=False,
            context=call.context,
        )

    return wrapper


def _make_fallback_handler(
    hass: HomeAssistant,
    entry: ConfigEntry,
    action: Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]],
) -> Callable[[ServiceCall], Coroutine[Any, Any, None]]:
    async def handler(call: ServiceCall) -> None:
        data: Dict[str, Any] = dict(call.data)
        await action(hass, entry, data)

    return handler


async def async_setup_services(hass: HomeAssistant) -> None:
    """Nastavení základních služeb pro OIG Cloud."""
    await asyncio.sleep(0)

    async def handle_update_solar_forecast(call: ServiceCall) -> OigResponse:
        """Zpracování služby pro manuální aktualizaci solární předpovědi."""
        entity_ids: Optional[list[str]] = call.data.get("entity_id")
        results: list[dict[str, Any]] = []
        for entry_id, entry_data in _iter_entry_data(hass):
            results.append(
                await _update_solar_forecast_for_entry(
                    entry_id, entry_data, entity_ids
                )
            )
        updated = [item for item in results if item["status"] == "updated"]
        skipped = [item for item in results if item["status"] == "skipped"]
        errors = [item for item in results if item["status"] == "error"]
        return {
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "results": results,
        }

    async def handle_save_dashboard_tiles(call: ServiceCall) -> None:
        """Zpracování služby pro uložení konfigurace dashboard tiles."""
        await _save_dashboard_tiles_config(hass, call.data.get("config"))

    async def handle_get_dashboard_tiles(call: ServiceCall) -> OigResponse:
        """Služba pro načtení konfigurace dashboard tiles."""
        return await _load_dashboard_tiles_config(hass)

    async def handle_check_balancing(call: ServiceCall) -> OigResponse:
        """Manuálně spustí balancing kontrolu přes BalancingManager."""
        return await _run_manual_balancing_checks(hass, call)

    service_definitions = [
        (
            "update_solar_forecast",
            handle_update_solar_forecast,
            SOLAR_FORECAST_UPDATE_SCHEMA,
            SupportsResponse.OPTIONAL,
            f"Zaregistrovány základní služby pro {DOMAIN}",
        ),
        (
            "save_dashboard_tiles",
            handle_save_dashboard_tiles,
            vol.Schema({vol.Required("config"): cv.string}),
            SupportsResponse.NONE,
            "Registered save_dashboard_tiles service",
        ),
        (
            "get_dashboard_tiles",
            handle_get_dashboard_tiles,
            vol.Schema({}),
            SupportsResponse.OPTIONAL,
            "Registered get_dashboard_tiles service",
        ),
        (
            "check_balancing",
            handle_check_balancing,
            CHECK_BALANCING_SCHEMA,
            SupportsResponse.OPTIONAL,
            "Registered check_balancing service",
        ),
    ]
    _register_service_definitions(hass, service_definitions)


async def async_setup_entry_services_with_shield(
    hass: HomeAssistant, entry: ConfigEntry, shield: Any
) -> None:
    """Setup entry-specific services with shield protection - direct shield parameter."""
    _LOGGER.debug("Setting up entry services for %s with shield", entry.entry_id)
    _LOGGER.debug("Shield object: %s", shield)
    _LOGGER.debug("Shield type: %s", type(shield))

    if not shield:
        _LOGGER.debug("ServiceShield not provided, falling back to regular setup")
        await async_setup_entry_services_fallback(hass, entry)
        return

    if hass.services.has_service(DOMAIN, "set_box_mode"):
        _LOGGER.debug("Entry services already registered, skipping")
        return

    _LOGGER.debug("Registering all entry services with shield protection")
    service_actions = _entry_service_actions(shielded=True)
    _register_entry_services(
        hass,
        entry,
        service_actions,
        lambda service_name, action: _wrap_with_shield(
            hass, entry, shield, service_name, action
        ),
    )
    _register_boiler_services(hass, entry)

    _LOGGER.info("All entry services registered with shield protection")


async def async_setup_entry_services(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Setup entry-specific services with optional shield protection."""
    _LOGGER.debug("Setting up entry services for %s", entry.entry_id)
    shield = hass.data[DOMAIN].get("shield")

    if shield:
        _LOGGER.debug("Using shield protection for services")
        await async_setup_entry_services_with_shield(hass, entry, shield)
    else:
        _LOGGER.debug("Shield not available, using fallback services")
        await async_setup_entry_services_fallback(hass, entry)


async def async_setup_entry_services_fallback(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Setup entry-specific services WITHOUT shield protection as fallback."""
    await asyncio.sleep(0)
    _LOGGER.info("Registering fallback services for entry %s", entry.entry_id)
    if hass.services.has_service(DOMAIN, "set_box_mode"):
        _LOGGER.info("Services already registered, skipping fallback registration")
        return

    _LOGGER.info("No existing services found, registering all fallback services")
    services_to_register = _entry_service_actions(shielded=False)
    _register_entry_services(
        hass,
        entry,
        services_to_register,
        lambda service_name, action: _make_fallback_handler(
            hass, entry, _with_precheck(service_name, action)
        ),
    )

    _LOGGER.info("All fallback services registration completed")


def _entry_service_actions(
    *, shielded: bool
) -> list[
    tuple[
        str,
        Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]],
        VolSchemaType,
    ]
]:
    if shielded:
        return [
            ("set_box_mode", _shield_set_box_mode, SET_BOX_MODE_SCHEMA),
            ("set_grid_delivery", _shield_set_grid_delivery, SET_GRID_DELIVERY_SCHEMA),
            ("set_boiler_mode", _shield_set_boiler_mode, SET_BOILER_MODE_SCHEMA),
            ("set_formating_mode", _shield_set_formating_mode, SET_FORMATING_MODE_SCHEMA),
            ("battery_export", _shield_battery_export, BATTERY_EXPORT_SCHEMA),
            ("stop_battery_export", _shield_stop_battery_export, STOP_BATTERY_EXPORT_SCHEMA),
        ]
    return [
        ("set_box_mode", _fallback_set_box_mode, SET_BOX_MODE_SCHEMA),
        ("set_boiler_mode", _fallback_set_boiler_mode, SET_BOILER_MODE_SCHEMA),
        ("set_grid_delivery", _fallback_set_grid_delivery, SET_GRID_DELIVERY_SCHEMA),
        ("set_formating_mode", _fallback_set_formating_mode, SET_FORMATING_MODE_SCHEMA),
        ("battery_export", _action_battery_export, BATTERY_EXPORT_SCHEMA),
        ("stop_battery_export", _action_stop_battery_export, STOP_BATTERY_EXPORT_SCHEMA),
    ]


def _register_entry_services(
    hass: HomeAssistant,
    entry: ConfigEntry,
    services: Iterable[
        tuple[
            str,
            Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]],
            VolSchemaType,
        ]
    ],
    handler_factory: Callable[
        [str, Callable[[HomeAssistant, ConfigEntry, Dict[str, Any]], Awaitable[None]]],
        Callable[[ServiceCall], Coroutine[Any, Any, None]],
    ],
) -> None:
    for service_name, action, schema in services:
        handler = handler_factory(service_name, action)
        try:
            hass.services.async_register(DOMAIN, service_name, handler, schema=schema)
            _LOGGER.info("Successfully registered %s service: %s", entry.entry_id, service_name)
        except Exception as exc:
            _LOGGER.error("Failed to register service %s: %s", service_name, exc)


def _register_boiler_services(hass: HomeAssistant, entry: ConfigEntry) -> None:
    boiler_coordinator = hass.data[DOMAIN].get(entry.entry_id, {}).get("boiler_coordinator")
    if not boiler_coordinator:
        return
    try:
        from .boiler import setup_boiler_services

        setup_boiler_services(hass, entry.entry_id, boiler_coordinator)
        _LOGGER.info("Boiler services registered")
    except Exception as exc:
        _LOGGER.error("Failed to register boiler services: %s", exc, exc_info=True)


def _is_empty_dashboard_tiles(config: Optional[dict[str, Any]]) -> bool:
    """True when a tiles config has no tiles at all (fresh defaults or a wipe)."""
    if not isinstance(config, dict):
        return True
    left = config.get("tiles_left") or []
    right = config.get("tiles_right") or []
    return not any(left) and not any(right)


async def _save_dashboard_tiles_config(
    hass: HomeAssistant, config_str: Optional[str]
) -> None:
    import json

    if not config_str:
        _LOGGER.error("Dashboard tiles config is empty")
        return

    try:
        config = json.loads(config_str)
        _validate_dashboard_tiles_config(config)

        from homeassistant.helpers.storage import Store

        store: Store[dict[str, Any]] = Store(
            hass, version=1, key=STORAGE_KEY_DASHBOARD_TILES
        )
        backup_store: Store[dict[str, Any]] = Store(
            hass, version=1, key=STORAGE_KEY_DASHBOARD_TILES_BACKUP
        )

        # Snapshot the value being overwritten into the backup key BEFORE
        # saving the new one — so a save that wipes current (e.g. an empty
        # config from regressed client state) still leaves a recoverable
        # last-known-good config behind.
        previous = await store.async_load()
        if isinstance(previous, dict) and not _is_empty_dashboard_tiles(previous):
            await backup_store.async_save(previous)

        await store.async_save(config)

        _LOGGER.info(
            "Dashboard tiles config saved successfully: %s left, %s right",
            len(config.get("tiles_left", [])),
            len(config.get("tiles_right", [])),
        )

    except json.JSONDecodeError as e:
        _LOGGER.error("Invalid JSON in dashboard tiles config: %s", e)
    except ValueError as e:
        _LOGGER.error("Invalid dashboard tiles config structure: %s", e)
    except Exception as e:
        _LOGGER.error("Failed to save dashboard tiles config: %s", e)


async def _load_dashboard_tiles_config(hass: HomeAssistant) -> dict:
    try:
        from homeassistant.helpers.storage import Store

        store: Store[dict[str, Any]] = Store(
            hass, version=1, key=STORAGE_KEY_DASHBOARD_TILES
        )
        config = await store.async_load()
        if not _is_empty_dashboard_tiles(config):
            _LOGGER.info("Dashboard tiles config loaded from storage")
            return {"config": config}

        # Current is empty/missing — try the backup before reporting nothing,
        # which would otherwise let the frontend persist DEFAULT_TILES_CONFIG
        # back over a still-recoverable backup.
        backup_store: Store[dict[str, Any]] = Store(
            hass, version=1, key=STORAGE_KEY_DASHBOARD_TILES_BACKUP
        )
        backup = await backup_store.async_load()
        if isinstance(backup, dict) and not _is_empty_dashboard_tiles(backup):
            recovered_count = len([t for t in (backup.get("tiles_left") or []) if t]) + len(
                [t for t in (backup.get("tiles_right") or []) if t]
            )
            _LOGGER.warning(
                "Dashboard tiles config was empty, recovered %s tiles from backup",
                recovered_count,
            )
            return {"config": backup}

        _LOGGER.info("No dashboard tiles config found in storage")
        return {"config": None}

    except Exception as e:
        _LOGGER.error("Failed to load dashboard tiles config: %s", e)
        return {"config": None}


def _validate_dashboard_tiles_config(config: Any) -> None:
    if not isinstance(config, dict):
        raise ValueError("Config must be a JSON object")
    required_keys = ["tiles_left", "tiles_right", "version"]
    for key in required_keys:
        if key not in config:
            raise ValueError(f"Missing required key: {key}")


def _serialize_dt(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _iter_balancing_managers(
    hass: HomeAssistant, requested_box: Optional[str]
) -> List[tuple[str, Any, Optional[str]]]:
    managers: List[tuple[str, Any, Optional[str]]] = []
    domain_data = hass.data.get(DOMAIN, {})

    for entry_id, entry_data in domain_data.items():
        if not isinstance(entry_data, dict) or entry_id == "shield":
            continue
        balancing_manager = entry_data.get("balancing_manager")
        if not balancing_manager:
            continue
        manager_box_id = getattr(balancing_manager, "box_id", None)
        if requested_box and manager_box_id != requested_box:
            continue
        managers.append((entry_id, balancing_manager, manager_box_id))
    return managers


def _build_balancing_plan_result(
    entry_id: str, manager_box_id: Optional[str], plan: Any
) -> Dict[str, Any]:
    return {
        "entry_id": entry_id,
        "box_id": manager_box_id,
        "plan_mode": plan.mode.value,
        "reason": plan.reason,
        "holding_start": _serialize_dt(plan.holding_start),
        "holding_end": _serialize_dt(plan.holding_end),
        "priority": plan.priority.value,
    }


def _build_no_plan_result(entry_id: str, manager_box_id: Optional[str]) -> Dict[str, Any]:
    return {
        "entry_id": entry_id,
        "box_id": manager_box_id,
        "plan_mode": None,
        "reason": "no_plan_needed",
    }


def _build_error_result(
    entry_id: str, manager_box_id: Optional[str], err: Exception
) -> Dict[str, Any]:
    return {
        "entry_id": entry_id,
        "box_id": manager_box_id,
        "error": str(err),
    }


async def _run_manual_balancing_checks(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    requested_box = call.data.get("box_id")
    force_balancing = call.data.get("force", False)
    results: List[Dict[str, Any]] = []

    for entry_id, balancing_manager, manager_box_id in _iter_balancing_managers(
        hass, requested_box
    ):
        try:
            plan = await balancing_manager.check_balancing(force=force_balancing)
            if plan:
                results.append(_build_balancing_plan_result(entry_id, manager_box_id, plan))
                _LOGGER.info(
                    "Manual balancing check created %s plan for box %s (%s)",
                    plan.mode.value,
                    manager_box_id,
                    plan.reason,
                )
            else:
                results.append(_build_no_plan_result(entry_id, manager_box_id))
                _LOGGER.info(
                    "Manual balancing check executed for box %s - no plan needed",
                    manager_box_id,
                )
        except Exception as err:
            _LOGGER.error(
                "Manual balancing check failed for box %s: %s",
                manager_box_id or "unknown",
                err,
                exc_info=True,
            )
            results.append(_build_error_result(entry_id, manager_box_id, err))

    if not results:
        _LOGGER.warning(
            "Manual balancing check: no BalancingManager instances matched box_id=%s",
            requested_box or "any",
        )

    return {
        "requested_box_id": requested_box,
        "processed_entries": len(results),
        "results": results,
    }


async def async_unload_services(hass: HomeAssistant) -> None:
    """Odregistrace služeb při unload integrace."""
    await asyncio.sleep(0)
    services_to_remove = [
        "update_solar_forecast",
        "save_dashboard_tiles",
        "set_box_mode",
        "set_grid_delivery",
        "set_boiler_mode",
        "set_formating_mode",
        "battery_export",
        "stop_battery_export",
        "plan_boiler_heating",
        "apply_boiler_plan",
        "cancel_boiler_plan",
    ]

    for service in services_to_remove:
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
    _LOGGER.debug("All services unloaded")
