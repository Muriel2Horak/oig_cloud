"""The OIG Cloud integration."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import voluptuous as vol
from typing import TYPE_CHECKING, Any, Dict

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .shared.background import start_background
from .lib.oig_cloud_client.api.oig_cloud_api import OigCloudApi, OigCloudAuthError
from .const import (
    CONF_AUTO_MODE_SWITCH,
    CONF_CHARGE_RATE_KW,
    CONF_EXTENDED_SCAN_INTERVAL,
    CONF_PASSWORD,
    CONF_PLANNING_MIN_PERCENT,
    CONF_STANDARD_SCAN_INTERVAL,
    CONF_USERNAME,
    DEFAULT_CHARGE_RATE_KW,
    DEFAULT_PLANNING_MIN_PERCENT,
    DOMAIN,
)

from .core.coordinator import OigCloudCoordinator
from .core.data_source import (
    DATA_SOURCE_CLOUD_ONLY,
    DEFAULT_DATA_SOURCE_MODE,
    DEFAULT_LOCAL_EVENT_DEBOUNCE_MS,
    DEFAULT_PROXY_STALE_MINUTES,
    DataSourceController,
    get_configured_mode,
    get_data_source_state,
    init_data_source_state,
)
from .config_migration import (
    register_transform,
    restore_last_backup,
    run_migration,
    strip_dead_keys,
)
from .config_deprecation import (
    ALIAS_COMPAT_CURRENT_VERSION,
    LegacyOptionsMigrationRequired,
    deprecation_status,
)
from .config.promote_defaults import promote_blank_enum_defaults
from .shared.logging import is_telemetry_opted_out, resolve_no_telemetry

if TYPE_CHECKING:
    from .core.data_source import DataSourceState


BalancingManager: Any = None

# OPRAVA: Bezpečný import BalancingManager s try/except
try:
    from .battery_forecast.balancing import BalancingManager as ImportedBalancingManager

    BalancingManager = ImportedBalancingManager

    _LOGGER_TEMP = logging.getLogger(__name__)
    _LOGGER_TEMP.debug("oig_cloud: BalancingManager import OK")
except Exception as err:
    _LOGGER_TEMP = logging.getLogger(__name__)
    _LOGGER_TEMP.error(
        "oig_cloud: Failed to import BalancingManager: %s", err, exc_info=True
    )

_LOGGER = logging.getLogger(__name__)


def _ai_task_platform_available() -> bool:
    """Return whether HA exposes and can import the optional AI task platform."""
    if not hasattr(Platform, "AI_TASK"):
        return False
    try:
        __import__("homeassistant.components.ai_task")
    except (AttributeError, ImportError):
        return False
    return True


PLATFORMS = [Platform.SENSOR, Platform.SWITCH]
if _ai_task_platform_available():  # HA >= 2025.8; AI is optional (SCOPE-REVISION #5)
    PLATFORMS.append(Platform.AI_TASK)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# OPRAVA: Definujeme všechny možné box modes pro konzistenci
ALL_BOX_MODES = ["Home 1", "Home 2", "Home 3", "Home UPS", "Home 5", "Home 6"]
_MIGRATION_RESTORE_SCHEMA = vol.Schema({vol.Required("entry_id"): cv.string})
_MIGRATION_RESTORE_SERVICE = "restore_migration_backup"
_MIGRATION_FAILURES_KEY = "migration_failures"


def _read_manifest_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _migration_failure_issue_id(entry_id: str) -> str:
    return f"config_migration_failed_{entry_id}"


def _record_migration_failure_status(
    hass: HomeAssistant,
    entry: ConfigEntry,
    err: Any,
) -> None:
    entry_id = str(getattr(entry, "entry_id", "") or getattr(err, "entry_id", ""))
    issue_id = _migration_failure_issue_id(entry_id)
    status: dict[str, Any] = {
        "code": getattr(err, "code", "migration_error"),
        "entry_id": entry_id,
        "issue_id": issue_id,
    }
    cause = getattr(err, "__cause__", None)
    if cause is not None:
        status["cause_type"] = type(cause).__name__
    hass.data.setdefault(DOMAIN, {}).setdefault(_MIGRATION_FAILURES_KEY, {})[
        entry_id
    ] = status
    try:
        from homeassistant.helpers import issue_registry as ir
        from homeassistant.helpers.issue_registry import IssueSeverity

        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            severity=IssueSeverity.WARNING,
            translation_key="config_migration_failed",
            translation_placeholders={"entry_id": entry_id, "code": status["code"]},
        )
    except Exception as exc:
        _LOGGER.debug(
            "HA repair issue registry unavailable for config migration: %s",
            exc,
        )


def _clear_migration_failure_status(hass: HomeAssistant, entry: ConfigEntry) -> None:
    entry_id = str(getattr(entry, "entry_id", ""))
    issue_id = _migration_failure_issue_id(entry_id)
    failures = hass.data.get(DOMAIN, {}).get(_MIGRATION_FAILURES_KEY)
    if isinstance(failures, dict):
        failures.pop(entry_id, None)
    try:
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(hass, DOMAIN, issue_id)
    except Exception as exc:
        _LOGGER.debug(
            "HA repair issue registry unavailable while clearing config migration: %s",
            exc,
        )


async def _setup_telemetry(hass: HomeAssistant, email_hash: str) -> None:
    """Legacy bootstrap kept as a no-op after New Relic removal."""
    _ = hass
    _ = email_hash


def _ensure_data_source_option_defaults(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    defaults = {
        "data_source_mode": DEFAULT_DATA_SOURCE_MODE,
        "local_proxy_stale_minutes": DEFAULT_PROXY_STALE_MINUTES,
        "local_event_debounce_ms": DEFAULT_LOCAL_EVENT_DEBOUNCE_MS,
    }

    options = dict(entry.options)
    updated = False
    for key, default in defaults.items():
        if options.get(key) is None:
            options[key] = default
            updated = True

    if updated:
        hass.config_entries.async_update_entry(entry, options=options)


def _infer_box_id_from_local_entities(hass: HomeAssistant) -> str | None:
    """Best-effort inference of box_id from existing oig_local entity_ids.

    Expected local entity_id patterns:
        sensor.oig_local_<box_id>_<suffix>  (current)
        sensor.<box_id>_tbl_<suffix>         (legacy)
        sensor.<box_id>_proxy_control_<suffix> (legacy)
    """
    try:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(hass)
        ids: set[str] = set()
        pat = re.compile(r"^sensor\.oig_local_(\d+)_")
        pat_legacy = re.compile(r"^sensor\.(\d+)_(?:tbl_|proxy_control_)")
        for ent in reg.entities.values():
            m = pat.match(ent.entity_id)
            if m:
                ids.add(m.group(1))
                continue
            m = pat_legacy.match(ent.entity_id)
            if m:
                ids.add(m.group(1))
        if len(ids) == 1:
            return next(iter(ids))
        return None
    except Exception as err:
        _LOGGER.debug("Failed to infer local box_id: %s", err, exc_info=True)
        return None


def _legacy_planner_migration_transform(
    options: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Return planner migration updates plus keys removed from legacy migration."""
    migrated = dict(options)
    _migrate_legacy_planner_options(migrated)
    removed: list[str] = _purge_obsolete_planner_options(migrated)
    if "max_price_conf" in options and "max_price_conf" not in migrated:
        removed.append("max_price_conf")

    for key, default in _get_planner_defaults().items():
        if migrated.get(key) is None:
            migrated[key] = default

    updates = {
        key: value
        for key, value in migrated.items()
        if options.get(key) != value
    }
    return updates, removed


register_transform(_legacy_planner_migration_transform)


def _get_planner_defaults() -> dict[str, Any]:
    """Return default planner options."""
    return {
        CONF_AUTO_MODE_SWITCH: False,
        "min_capacity_percent": DEFAULT_PLANNING_MIN_PERCENT,
        CONF_PLANNING_MIN_PERCENT: DEFAULT_PLANNING_MIN_PERCENT,
        "target_capacity_percent": 80.0,
        "max_ups_price_czk": 10.0,
        "home_charge_rate": DEFAULT_CHARGE_RATE_KW,
        CONF_CHARGE_RATE_KW: DEFAULT_CHARGE_RATE_KW,
        "cheap_window_percentile": 30,
    }


def _migrate_legacy_planner_options(
    options: dict[str, Any],
    current_version: int = ALIAS_COMPAT_CURRENT_VERSION,
) -> None:
    """Migrate legacy planner options to new format."""
    status = deprecation_status(options=options, current_version=current_version)
    if not status.accepted:
        raise LegacyOptionsMigrationRequired(status)
    for warning in status.warnings:
        _LOGGER.warning(
            "deprecated planner option %s remains accepted until migration version %s",
            warning["key"],
            warning["compat_until_version"],
        )

    if options.get(CONF_PLANNING_MIN_PERCENT) is None:
        legacy_min = options.get("min_capacity_percent")
        options[CONF_PLANNING_MIN_PERCENT] = (
            legacy_min if isinstance(legacy_min, (int, float)) else DEFAULT_PLANNING_MIN_PERCENT
        )
    if options.get(CONF_CHARGE_RATE_KW) is None:
        legacy_rate = options.get("home_charge_rate")
        options[CONF_CHARGE_RATE_KW] = (
            legacy_rate if isinstance(legacy_rate, (int, float)) else DEFAULT_CHARGE_RATE_KW
        )

    if "max_price_conf" in options and "max_ups_price_czk" not in options:
        try:
            options["max_ups_price_czk"] = float(options.get("max_price_conf", 10.0))
        except (TypeError, ValueError) as err:
            _LOGGER.debug("Planner option conversion failed: %s", err, exc_info=True)
            options["max_ups_price_czk"] = 10.0
        options.pop("max_price_conf", None)


def _purge_obsolete_planner_options(options: dict[str, Any]) -> list[str]:
    """Remove obsolete planner options and return list of removed keys."""
    obsolete_keys = {
        "enable_cheap_window_ups",
        "cheap_window_max_intervals",
        "cheap_window_soc_guard_kwh",
        "enable_economic_charging",
        "min_savings_margin",
        "safety_margin_percent",
        "percentile_conf",
    }
    removed = [k for k in options if k in obsolete_keys]
    for k in removed:
        options.pop(k, None)
    return removed


def _apply_planner_defaults(entry: ConfigEntry, options: dict[str, Any], defaults: dict[str, Any]) -> tuple[bool, list[str]]:
    """Apply default values to missing options. Returns (updated, missing_keys)."""
    missing_keys = [key for key in defaults.keys() if entry.options.get(key) is None]
    updated = False
    for key, default in defaults.items():
        if options.get(key) is None:
            options[key] = default
            updated = True
    return updated, missing_keys


def _register_migration_restore_service(hass: HomeAssistant) -> None:
    """Register migration restore service once."""
    services = getattr(hass, "services", None)
    if services is None:
        return
    if services.has_service(DOMAIN, _MIGRATION_RESTORE_SERVICE):
        return

    async def _handle_restore_migration_backup(call: ServiceCall) -> None:
        if not call.context.user_id:
            raise HomeAssistantError("Admin restore requires authenticated user")

        user = await hass.auth.async_get_user(call.context.user_id)
        if not user or not user.is_admin:
            raise HomeAssistantError("Admin restore requires admin account")

        entry = hass.config_entries.async_get_entry(call.data["entry_id"])
        if entry is None:
            raise HomeAssistantError("Config entry not found")

        if not await restore_last_backup(hass, entry):
            raise HomeAssistantError("No migration backup available to restore")

    services.async_register(
        DOMAIN,
        _MIGRATION_RESTORE_SERVICE,
        _handle_restore_migration_backup,
        schema=_MIGRATION_RESTORE_SCHEMA,
    )


def _ensure_planner_option_defaults(hass: HomeAssistant, entry: ConfigEntry):
    """Ensure planner-related options exist on legacy config entries."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        options = dict(entry.options)
        updates, removed = _legacy_planner_migration_transform(options)
        if updates or removed:
            migrated = dict(entry.options)
            migrated.update(updates)
            for key in removed:
                migrated.pop(key, None)
            hass.config_entries.async_update_entry(entry, options=migrated)
        return None

    async def _run_planner_migration() -> bool:
        # Task 7: migration helpers surface failures as classified
        # `MigrationError` subclasses instead of silent fallbacks. Log the
        # classified info so entry setup keeps a recoverable state.
        from .config_migration import MigrationError  # local import: avoid cycle

        try:
            migrated = await run_migration(hass, entry)
            stripped = await strip_dead_keys(hass, entry)
            _clear_migration_failure_status(hass, entry)
            return bool(migrated or stripped)
        except MigrationError as err:
            _LOGGER.error(
                "config migration failed for %s: code=%s entry_id=%s cause=%s",
                entry.entry_id,
                err.code,
                err.entry_id,
                type(err.__cause__).__name__ if err.__cause__ else "none",
            )
            _record_migration_failure_status(hass, entry, err)
            raise ConfigEntryNotReady(
                f"OIG Cloud config migration failed: {err.code}"
            ) from err

    return _run_planner_migration()


async def async_setup(hass: HomeAssistant, config: Dict[str, Any]) -> bool:
    """Set up OIG Cloud integration."""
    _ = config
    _LOGGER.debug("OIG Cloud setup: starting")

    _LOGGER.debug("OIG Cloud setup: telemetry will be initialized per entry")

    # OPRAVA: ServiceShield se inicializuje pouze v async_setup_entry, ne zde
    # V async_setup pouze připravíme globální strukturu
    hass.data.setdefault(DOMAIN, {})
    _LOGGER.debug("OIG Cloud setup: global data structure prepared")

    # OPRAVA: Univerzální registrace statických cest pro všechny verze HA
    await _register_static_paths(hass)

    # OPRAVA: Odstranění volání _setup_frontend_panel z async_setup
    # Panel se registruje až v async_setup_entry kde máme přístup k entry
    # await _setup_frontend_panel(hass)  # ODSTRANĚNO

    _LOGGER.debug("OIG Cloud setup: completed")
    return True


async def _register_static_paths(hass: HomeAssistant) -> None:
    """Registrace statické cesty pro V2 dashboard (HA 2024.5+).

    V1 dashboard (``/oig_cloud_static`` → ``www/``) byl odstraněn; panel
    načítá výhradně V2 z ``www_v2/dist``.
    """
    from homeassistant.components.http import StaticPathConfig

    v2_path = "/oig_cloud_static_v2"
    v2_dir = hass.config.path("custom_components/oig_cloud/www_v2/dist")

    _LOGGER.info("Registering static path: %s -> %s", v2_path, v2_dir)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(v2_path, v2_dir, cache_headers=False)]
    )
    _LOGGER.info("✅ Static path registered successfully")


def _resolve_inverter_sn(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    inverter_sn = None
    opt_box = entry.options.get("box_id")
    if isinstance(opt_box, str) and opt_box.isdigit():
        return opt_box

    coordinator_data = (
        hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("coordinator")
    )
    if not coordinator_data:
        return None

    try:
        from .entities.base_sensor import resolve_box_id

        resolved = resolve_box_id(coordinator_data)
        if isinstance(resolved, str) and resolved.isdigit():
            inverter_sn = resolved
    except Exception as err:
        _LOGGER.debug("Failed to resolve inverter_sn: %s", err, exc_info=True)
        return None
    return inverter_sn


def _panel_title_for_inverter(inverter_sn: str) -> str:
    return (
        f"OIG Dashboard ({inverter_sn})"
        if inverter_sn != "unknown"
        else "OIG Cloud Dashboard"
    )


async def _load_manifest_version(hass: HomeAssistant) -> str:
    import json
    import os

    manifest_path = os.path.join(os.path.dirname(__file__), "manifest.json")
    try:
        manifest_data = await hass.async_add_executor_job(
            _read_manifest_file, manifest_path
        )
        manifest = json.loads(manifest_data)
        return manifest.get("version", "unknown")
    except Exception as exc:
        _LOGGER.warning("Could not load version from manifest: %s", exc)
        return "unknown"


def _resolve_install_id_hash(hass: HomeAssistant) -> str:
    core_uuid = str(hass.data.get("core.uuid", "")).strip()
    if not core_uuid:
        return ""
    return hashlib.sha256(core_uuid.encode("utf-8")).hexdigest()


async def _build_cloud_telemetry_context(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    from .shared.cloud_contract import resolve_telemetry_device_id

    try:
        device_id = resolve_telemetry_device_id(entry)
    except Exception as err:
        _LOGGER.debug("Failed to resolve telemetry device_id: %s", err, exc_info=True)
        device_id = None

    return {
        "device_id": device_id,
        "install_id_hash": _resolve_install_id_hash(hass),
        "integration_version": await _load_manifest_version(hass),
    }


async def _bind_session_manager_telemetry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    session_manager: Any,
) -> None:
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    telemetry_state = entry_data.get("telemetry")
    if not isinstance(telemetry_state, dict):
        return

    telemetry_state.setdefault("incident_dedupe", {})
    telemetry_state["cloud_context"] = await _build_cloud_telemetry_context(hass, entry)

    if hasattr(session_manager, "bind_telemetry_emitter"):
        session_manager.bind_telemetry_emitter(
            telemetry_state.get("emitter"),
            telemetry_state,
        )


def _build_dashboard_url(
    entry_id: str, inverter_sn: str, version: str, cache_bust: int
) -> str:
    return (
        "/oig_cloud_static_v2/index.html"
        f"?v={version}&t={cache_bust}&sn={inverter_sn}&entry_id={entry_id}"
    )


def _remove_existing_panel(hass: HomeAssistant, panel_id: str) -> None:
    from homeassistant.components import frontend

    if not hasattr(frontend, "async_remove_panel") or not callable(
        getattr(frontend, "async_remove_panel")
    ):
        return

    try:
        frontend.async_remove_panel(hass, panel_id, warn_if_unknown=False)
    except Exception as err:
        try:
            frontend.async_remove_panel(hass, panel_id)
        except Exception as fallback_err:
            _LOGGER.debug(
                "Failed to remove panel %s: %s (fallback: %s)",
                panel_id,
                err,
                fallback_err,
            )


def _register_frontend_panel(
    hass: HomeAssistant, panel_id: str, panel_title: str, dashboard_url: str
) -> None:
    from homeassistant.components import frontend

    if not hasattr(frontend, "async_register_built_in_panel"):
        _LOGGER.warning("Frontend async_register_built_in_panel not available")
        return

    register_func = getattr(frontend, "async_register_built_in_panel")
    if not callable(register_func):
        _LOGGER.warning("async_register_built_in_panel is not callable")
        return

    result = register_func(
        hass,
        "iframe",
        sidebar_title=panel_title,
        sidebar_icon="mdi:solar-power",
        frontend_url_path=panel_id,
        config={"url": dashboard_url},
        require_admin=False,
    )

    if hasattr(result, "__await__"):
        hass.async_create_task(result)

    _LOGGER.info("✅ Panel '%s' registered successfully", panel_title)


def _log_dashboard_entities(
    hass: HomeAssistant, entry: ConfigEntry, inverter_sn: str
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id].get("coordinator")
    if not coordinator or not coordinator.data:
        _LOGGER.warning("Dashboard: No coordinator data for entity checking")
        return

    entity_count = len(
        [
            k
            for k in hass.states.async_entity_ids()
            if k.startswith(f"sensor.oig_{inverter_sn}")
        ]
    )
    _LOGGER.info(
        "Dashboard: Found %s OIG entities for inverter %s",
        entity_count,
        inverter_sn,
    )

    key_entities = [
        f"sensor.oig_{inverter_sn}_remaining_usable_capacity",
    ]
    if entry.options.get("enable_solar_forecast", False):
        key_entities.append(f"sensor.oig_{inverter_sn}_solar_forecast")
    if entry.options.get("enable_battery_prediction", False):
        key_entities.append(f"sensor.oig_{inverter_sn}_battery_forecast")

    for entity_id in key_entities:
        entity_state = hass.states.get(entity_id)
        if entity_state:
            _LOGGER.debug(
                "Dashboard entity check: %s = %s", entity_id, entity_state.state
            )
        else:
            _LOGGER.debug("Dashboard entity not yet available: %s", entity_id)


async def _setup_frontend_panel(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Nastavení frontend panelu (pouze když je povolen)."""
    try:
        # Unikátní ID panelu pro tuto instanci
        panel_id = f"oig_cloud_dashboard_{entry.entry_id}"

        # OPRAVA: inverter_sn musí být numerické box_id (nikdy ne helper klíče jako "spot_prices")
        inverter_sn = _resolve_inverter_sn(hass, entry)

        if inverter_sn is None:
            inverter_sn = "unknown"
            _LOGGER.warning(
                "Dashboard setup: Unable to resolve numeric inverter_sn/box_id, using 'unknown'"
            )
        else:
            _LOGGER.info("Dashboard setup: Using inverter_sn = %s", inverter_sn)

        panel_title = _panel_title_for_inverter(inverter_sn)

        # Cache-busting: Přidat verzi + timestamp k URL pro vymazání browseru cache
        import time

        version = await _load_manifest_version(hass)

        # Přidat timestamp pro cache-busting při každém restartu
        cache_bust = int(time.time())

        # OPRAVA: Přidat parametry včetně v= a t= pro cache-busting
        dashboard_url = _build_dashboard_url(
            entry.entry_id, inverter_sn, version, cache_bust
        )

        _LOGGER.info("Dashboard URL: %s", dashboard_url)

        v2_panel_id = f"{panel_id}_v2"
        _remove_existing_panel(hass, panel_id)
        _remove_existing_panel(hass, v2_panel_id)
        _register_frontend_panel(hass, panel_id, panel_title, dashboard_url)

        _log_dashboard_entities(hass, entry, inverter_sn)

    except Exception as e:
        _LOGGER.error("Failed to setup frontend panel: %s", e)


async def _remove_frontend_panel(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Odebrání frontend panelu."""
    await asyncio.sleep(0)
    try:
        panel_id = f"oig_cloud_dashboard_{entry.entry_id}"

        from homeassistant.components import frontend

        # Pokus o odebrání panelu
        if hasattr(frontend, "async_remove_panel") and callable(
            getattr(frontend, "async_remove_panel")
        ):
            try:
                frontend.async_remove_panel(hass, panel_id, warn_if_unknown=False)
                _LOGGER.info("✅ Panel removed: %s", panel_id)
            except ValueError as ve:
                if "unknown panel" in str(ve).lower():
                    _LOGGER.debug(
                        "Panel %s was already removed or never existed", panel_id
                    )
                else:
                    _LOGGER.warning("Error removing panel %s: %s", panel_id, ve)
            except Exception as remove_err:
                try:
                    frontend.async_remove_panel(hass, panel_id)
                except Exception:
                    _LOGGER.debug(
                        "Panel removal handled (panel may not exist): %s", remove_err
                    )
            _remove_existing_panel(hass, f"{panel_id}_v2")
        else:
            _LOGGER.debug("async_remove_panel not available")

    except Exception as e:
        # OPRAVA: Všechny chyby logujeme jako debug, protože jsou očekávané
        _LOGGER.debug("Panel removal handled gracefully: %s", e)


def _is_boiler_unique_id(unique_id: str) -> bool:
    return "_boiler_" in unique_id


def _migrate_boiler_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Deprecated: no boiler entity migration (OIG Box sensors stay in base module)."""
    pass


def _maybe_rename_entity_id(
    entity_registry: Any,
    entity_id: str,
    unique_id: str,
    duplicate_pattern: re.Pattern[str],
) -> tuple[str, bool]:
    entity_id_match = duplicate_pattern.match(entity_id)
    if not entity_id_match:
        return entity_id, False

    suffix = entity_id_match.group(2)
    base_entity_id = entity_id_match.group(1)

    if unique_id.endswith(suffix):
        return entity_id, False

    try:
        entity_registry.async_update_entity(entity_id, new_entity_id=base_entity_id)
        _LOGGER.info("🔄 Renamed entity: %s -> %s", entity_id, base_entity_id)
        return base_entity_id, True
    except Exception as err:
        _LOGGER.warning("⚠️ Failed to rename %s: %s", entity_id, err)
        return entity_id, False


def _maybe_enable_entity(entity_registry: Any, entity_id: str, entity: Any) -> bool:
    from homeassistant.helpers import entity_registry as er

    if entity.disabled_by != er.RegistryEntryDisabler.INTEGRATION:
        return False

    try:
        entity_registry.async_update_entity(entity_id, disabled_by=None)
        _LOGGER.info("✅ Re-enabled correct entity: %s", entity_id)
        return True
    except Exception as err:
        _LOGGER.warning("⚠️ Failed to enable %s: %s", entity_id, err)
        return False


def _is_duplicate_entity(
    entity_id: str, unique_id: str, duplicate_pattern: re.Pattern[str]
) -> bool:
    entity_id_match = duplicate_pattern.match(entity_id)
    if not entity_id_match:
        return False

    suffix = entity_id_match.group(2)
    return not unique_id.endswith(suffix)


def _build_new_unique_id(old_unique_id: str) -> str:
    if old_unique_id.startswith("oig_") and not old_unique_id.startswith(
        "oig_cloud_"
    ):
        return f"oig_cloud_{old_unique_id[4:]}"
    return f"oig_cloud_{old_unique_id}"


def _process_entity_unique_id(
    entity_registry: Any,
    entity: Any,
    duplicate_pattern: re.Pattern[str],
) -> dict[str, int]:
    old_unique_id = entity.unique_id
    entity_id = entity.entity_id

    if _is_boiler_unique_id(old_unique_id):
        _LOGGER.debug("Skipping boiler sensor (correct format): %s", entity_id)
        return {"skipped": 1}

    if old_unique_id.startswith("oig_cloud_"):
        updated_entity_id, renamed = _maybe_rename_entity_id(
            entity_registry, entity_id, old_unique_id, duplicate_pattern
        )
        enabled = _maybe_enable_entity(entity_registry, updated_entity_id, entity)
        return {
            "skipped": 1,
            "renamed": int(renamed),
            "enabled": int(enabled),
        }

    if _is_duplicate_entity(entity_id, old_unique_id, duplicate_pattern):
        try:
            entity_registry.async_remove(entity_id)
            _LOGGER.info(
                "🗑️ Removed duplicate entity: %s (unique_id=%s doesn't match entity_id suffix)",
                entity_id,
                old_unique_id,
            )
            return {"removed": 1}
        except Exception as err:
            _LOGGER.warning("⚠️ Failed to remove %s: %s", entity_id, err)
            return {}

    new_unique_id = _build_new_unique_id(old_unique_id)
    try:
        entity_registry.async_update_entity(entity_id, new_unique_id=new_unique_id)
        _LOGGER.info(
            "✅ Migrated entity %s: %s -> %s",
            entity_id,
            old_unique_id,
            new_unique_id,
        )
        return {"migrated": 1}
    except Exception as err:
        _LOGGER.warning("⚠️ Failed to migrate %s: %s", entity_id, err)
        return {}


def _apply_migration_deltas(counts: dict[str, int], deltas: dict[str, int]) -> None:
    for key, value in deltas.items():
        counts[key] = counts.get(key, 0) + value


def _build_migration_notification(
    renamed_count: int,
    removed_count: int,
    migrated_count: int,
    enabled_count: int,
) -> str:
    message_parts: list[str] = []

    if renamed_count > 0:
        message_parts.append(
            f"**Přejmenováno {renamed_count} entit**\n"
            "Entity s příponami (_2, _3) byly přejmenovány na správné názvy.\n\n"
        )

    if removed_count > 0:
        message_parts.append(
            f"**Odstraněno {removed_count} duplicitních entit**\n"
            "Byly to staré kolize s nesprávným unique_id.\n\n"
        )

    if migrated_count > 0:
        message_parts.append(
            f"**Migrováno {migrated_count} entit na nový formát unique_id**\n"
            "Všechny OIG entity nyní používají standardní formát `oig_cloud_*`.\n\n"
        )

    if enabled_count > 0:
        message_parts.append(
            f"**Povoleno {enabled_count} správných entit**\n"
            "Entity s novým formátem byly znovu aktivovány.\n\n"
        )

    message_parts.append(
        "**Co se stalo:**\n"
        "- Staré entity se přeregistrovaly s novým unique_id\n"
        "- Duplicity byly odstraněny\n"
        "- Všechny entity by měly fungovat normálně\n\n"
        "**Pokud něco nefunguje:**\n"
        "Reload integrace v Nastavení → Zařízení & Služby → OIG Cloud\n\n"
        "Toto je jednorázová migrace po aktualizaci integrace."
    )

    return "".join(message_parts)


def _strip_known_suffixes(value: str) -> str:
    for suffix in ("_analytics", "_shield"):
        if value.endswith(suffix):
            return value[: -len(suffix)]
    return value


def _extract_device_bases(device: Any) -> set[str]:
    id_values = [
        identifier[1]
        for identifier in device.identifiers
        if identifier and identifier[0] == DOMAIN and len(identifier) > 1
    ]
    return {
        _strip_known_suffixes(v) for v in id_values if isinstance(v, str) and v
    }


def _device_has_entities(entity_registry: Any, device_id: str) -> bool:
    from homeassistant.helpers import entity_registry as er

    return bool(er.async_entries_for_device(entity_registry, device_id))


def _is_valid_device_base(bases: set[str], allowlisted_bases: set[str]) -> bool:
    if not bases:
        return True
    if any(base in allowlisted_bases for base in bases):
        return True
    return all(base.isdigit() for base in bases)


async def _migrate_entity_unique_ids(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:  # noqa: C901
    """Migrace unique_id a cleanup duplicitních entit s _2, _3, atd."""
    _LOGGER.info("🔍 Starting _migrate_entity_unique_ids function...")
    from homeassistant.helpers import entity_registry as er

    entity_registry = er.async_get(hass)

    # Najdeme všechny OIG entity pro tento config entry
    entities = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    _LOGGER.info("📊 Found %s entities for config entry", len(entities))

    counts: dict[str, int] = {
        "migrated": 0,
        "skipped": 0,
        "removed": 0,
        "enabled": 0,
        "renamed": 0,
    }
    duplicate_pattern = re.compile(r"^(.+?)(_\d+)$")

    # Projdeme všechny entity a upravíme je
    for entity in entities:
        deltas = _process_entity_unique_id(entity_registry, entity, duplicate_pattern)
        _apply_migration_deltas(counts, deltas)

    # Summary
    _LOGGER.info(
        "📊 Migration summary: migrated=%s, removed=%s, renamed=%s, enabled=%s, skipped=%s",
        counts["migrated"],
        counts["removed"],
        counts["renamed"],
        counts["enabled"],
        counts["skipped"],
    )

    if counts["removed"] > 0 or counts["migrated"] > 0 or counts["renamed"] > 0:
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "OIG Cloud: Migrace entit dokončena",
                "message": _build_migration_notification(
                    counts["renamed"],
                    counts["removed"],
                    counts["migrated"],
                    counts["enabled"],
                ),
                "notification_id": "oig_cloud_migration_complete",
            },
        )

    if counts["renamed"] > 0:
        _LOGGER.info("🔄 Renamed %s entities to correct entity_id", counts["renamed"])
    if counts["migrated"] > 0:
        _LOGGER.info(
            "🔄 Migrated %s entities to new unique_id format", counts["migrated"]
        )
    if counts["removed"] > 0:
        _LOGGER.warning("🗑️ Removed %s duplicate entities", counts["removed"])
    if counts["enabled"] > 0:
        _LOGGER.info("✅ Re-enabled %s correct entities", counts["enabled"])
    if counts["skipped"] > 0:
        _LOGGER.debug(
            "⏭️ Skipped %s entities (already in correct format)", counts["skipped"]
        )


async def _cleanup_invalid_empty_devices(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Remove clearly-invalid devices (e.g., 'spot_prices', 'unknown') with no entities.

    This is a targeted/safe cleanup to get rid of stale registry entries created by
    older versions when box_id resolution was unstable.
    """
    await asyncio.sleep(0)
    try:
        from homeassistant.helpers import device_registry as dr

        device_registry = dr.async_get(hass)
        from homeassistant.helpers import entity_registry as er

        entity_registry = er.async_get(hass)

        # Non-numeric identifiers used by this integration that are still valid.
        allowlisted_bases = {"oig_bojler", "boiler"}

        devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
        removed: list[str] = []

        for device in devices:
            # Never remove devices that still have entities.
            if _device_has_entities(entity_registry, device.id):
                continue

            bases = _extract_device_bases(device)
            if _is_valid_device_base(bases, allowlisted_bases):
                continue

            device_registry.async_remove_device(device.id)
            removed.append(device.name or device.id)

        if removed:
            _LOGGER.info(
                "Removed %d stale OIG devices without entities: %s",
                len(removed),
                ", ".join(removed),
            )
    except Exception as err:
        _LOGGER.debug("Device registry cleanup failed (non-critical): %s", err)


async def _schedule_invalid_device_cleanup(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    if getattr(hass, "loop", None) is None:
        await _cleanup_invalid_empty_devices(hass, entry)
        return

    start_background(hass, _cleanup_invalid_empty_devices(hass, entry), "oig_cloud_cleanup_empty_devices")


def _migrate_enable_spot_prices_option(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if "enable_spot_prices" not in entry.options:
        return

    _LOGGER.info("🔄 Migrating enable_spot_prices to enable_pricing")
    new_options = dict(entry.options)
    if new_options.get("enable_spot_prices", False):
        new_options["enable_pricing"] = True
        _LOGGER.info("✅ Migrated: enable_spot_prices=True -> enable_pricing=True")
    new_options.pop("enable_spot_prices", None)
    hass.config_entries.async_update_entry(entry, options=new_options)
    _LOGGER.info("✅ Migration completed - enable_spot_prices removed from config")


def _init_entry_storage(hass: HomeAssistant, entry: ConfigEntry) -> None:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(entry.entry_id, {})


def _maybe_persist_box_id_from_proxy_or_local(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    try:
        options = dict(entry.options)
        if options.get("box_id"):
            return

        proxy_box = hass.states.get(
            "sensor.oig_local_oig_proxy_proxy_status_box_device_id"
        )
        if proxy_box and isinstance(proxy_box.state, str) and proxy_box.state.isdigit():
            options["box_id"] = proxy_box.state
            hass.config_entries.async_update_entry(entry, options=options)
            _LOGGER.info("Inferred box_id=%s from proxy sensor", proxy_box.state)
            return

        inferred = _infer_box_id_from_local_entities(hass)
        if inferred:
            options["box_id"] = inferred
            hass.config_entries.async_update_entry(entry, options=options)
            _LOGGER.info("Inferred box_id=%s from local entities", inferred)
    except Exception as err:
        _LOGGER.debug(
            "Inferring box_id from local entities failed (non-critical): %s", err
        )


async def _start_service_shield(
    hass: HomeAssistant, entry: ConfigEntry
) -> Any | None:
    service_shield = None
    try:
        from .shield.core import ServiceShield

        service_shield = ServiceShield(hass, entry)
        await service_shield.start()
        _LOGGER.info("ServiceShield inicializován a spuštěn")
    except Exception as err:
        _LOGGER.error("ServiceShield není dostupný - obecná chyba: %s", err)
        service_shield = None

    hass.data[DOMAIN][entry.entry_id]["service_shield"] = service_shield
    return service_shield


def _migrate_legacy_credentials_from_options(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    updated_data = dict(entry.data)
    changed = False

    if not updated_data.get(CONF_USERNAME):
        legacy_username = entry.options.get(CONF_USERNAME)
        if isinstance(legacy_username, str) and legacy_username.strip():
            updated_data[CONF_USERNAME] = legacy_username
            changed = True

    if not updated_data.get(CONF_PASSWORD):
        legacy_password = entry.options.get(CONF_PASSWORD)
        if isinstance(legacy_password, str) and legacy_password:
            updated_data[CONF_PASSWORD] = legacy_password
            changed = True

    if changed:
        hass.config_entries.async_update_entry(entry, data=updated_data)
        _LOGGER.info("Migrated legacy credentials from options to entry.data")


def _load_entry_auth_config(
    entry: ConfigEntry,
) -> tuple[str | None, str | None, bool, int, int]:
    username = entry.data.get(CONF_USERNAME) or entry.options.get(CONF_USERNAME)
    password = entry.data.get(CONF_PASSWORD) or entry.options.get(CONF_PASSWORD)

    no_telemetry = resolve_no_telemetry(entry)
    standard_scan_interval = entry.options.get("standard_scan_interval") or entry.data.get(
        CONF_STANDARD_SCAN_INTERVAL, 30
    )
    extended_scan_interval = entry.options.get("extended_scan_interval") or entry.data.get(
        CONF_EXTENDED_SCAN_INTERVAL, 300
    )
    _LOGGER.debug(
        "Using intervals: standard=%ss, extended=%ss",
        standard_scan_interval,
        extended_scan_interval,
    )
    return (
        username,
        password,
        no_telemetry,
        standard_scan_interval,
        extended_scan_interval,
    )


async def _ensure_live_data_enabled(
    oig_api: OigCloudApi,
) -> None:
    _LOGGER.debug("Kontrola, zda jsou v aplikaci OIG Cloud zapnutá 'Živá data'...")
    try:
        test_stats = await oig_api.get_stats()
        if test_stats:
            first_device = next(iter(test_stats.values())) if test_stats else None
            if not first_device or "actual" not in first_device:
                _LOGGER.error(
                    "❌ KRITICKÁ CHYBA: V aplikaci OIG Cloud nejsou zapnutá 'Živá data'! "
                    "API odpověď neobsahuje element 'actual'. "
                    "Uživatel musí v mobilní aplikaci zapnout: Nastavení → Přístup k datům → Živá data"
                )
                raise ConfigEntryNotReady(
                    "V aplikaci OIG Cloud nejsou zapnutá 'Živá data'. "
                    "Zapněte je v mobilní aplikaci OIG Cloud (Nastavení → Přístup k datům → Živá data) "
                    "a restartujte Home Assistant."
                )
            _LOGGER.info(
                "✅ Kontrola živých dat úspěšná - element 'actual' nalezen v API odpovědi"
            )
        else:
            _LOGGER.warning(
                "API vrátilo prázdnou odpověď, přeskakuji kontrolu živých dat"
            )
    except ConfigEntryNotReady:
        raise
    except Exception as err:
        _LOGGER.warning("Nelze ověřit stav živých dat: %s", err)


async def _init_session_manager_and_coordinator(
    hass: "HomeAssistant",
    entry: "ConfigEntry",
    username: str,
    password: str,
    no_telemetry: bool,
    standard_scan_interval: int,
    extended_scan_interval: int,
) -> tuple[OigCloudCoordinator, Any]:
    oig_api = OigCloudApi(username, password, no_telemetry)

    from .api.oig_cloud_session_manager import OigCloudSessionManager

    session_manager = OigCloudSessionManager(oig_api)
    await _bind_session_manager_telemetry(hass, entry, session_manager)

    state = get_data_source_state(hass, entry.entry_id)
    should_check_cloud_now = state.effective_mode == DATA_SOURCE_CLOUD_ONLY

    coordinator = OigCloudCoordinator(
        hass, session_manager, standard_scan_interval, extended_scan_interval, entry
    )
    startup_cache_loaded = False
    try:
        startup_cache_loaded = await coordinator.async_hydrate_startup_cache()
    except Exception as err:
        _LOGGER.debug("Coordinator startup cache hydrate failed: %s", err)

    has_box_id = False
    try:
        box_id = entry.options.get("box_id")
        has_box_id = isinstance(box_id, str) and box_id.isdigit()
    except Exception:
        has_box_id = False

    can_defer_cloud_refresh = startup_cache_loaded

    if not should_check_cloud_now:
        _LOGGER.info(
            "Local telemetry mode active (configured=%s, local_ok=%s) – skipping initial cloud authentication and live-data check",
            state.configured_mode,
            state.local_available,
        )

    _LOGGER.debug("Priming coordinator startup data...")
    try:
        entry_state = getattr(entry, "state", None)
        if can_defer_cloud_refresh:
            _LOGGER.info(
                "Startup using cached coordinator state; deferring initial refresh "
                "(cloud_now=%s, has_box_id=%s)",
                should_check_cloud_now,
                has_box_id,
            )
        elif (
            not should_check_cloud_now
            and entry_state != ConfigEntryState.SETUP_IN_PROGRESS
            and hasattr(coordinator, "async_refresh")
        ):
            await coordinator.async_refresh()
        else:
            await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        if (should_check_cloud_now and not can_defer_cloud_refresh) and coordinator.data is None:
            _LOGGER.error("Initial coordinator refresh failed without cached data: %s", err)
            raise ConfigEntryNotReady("No data received from OIG Cloud API") from err
        _LOGGER.warning(
            "Initial coordinator refresh failed but startup will continue with cached/local data: %s",
            err,
        )

    if (should_check_cloud_now and not can_defer_cloud_refresh) and coordinator.data is None:
        _LOGGER.error("Failed to get initial data from coordinator")
        raise ConfigEntryNotReady("No data received from OIG Cloud API")

    if isinstance(coordinator.data, dict):
        _LOGGER.debug("Coordinator startup data ready: %s devices", len(coordinator.data))
    else:
        _LOGGER.debug("Coordinator startup data not yet available; continuing setup")

    try:
        options = dict(entry.options)
        if not options.get("box_id") and coordinator.data:
            box_id = next(
                (str(k) for k in coordinator.data.keys() if str(k).isdigit()),
                None,
            )
            if box_id:
                options["box_id"] = box_id
                hass.config_entries.async_update_entry(entry, options=options)
                _LOGGER.info("Persisted box_id=%s into config entry options", box_id)
    except Exception as err:
        _LOGGER.debug("Persisting box_id failed (non-critical): %s", err)

    return coordinator, session_manager


def _resolve_entry_box_id(entry: ConfigEntry, coordinator: OigCloudCoordinator | None) -> str | None:
    try:
        opt_box = entry.options.get("box_id")
        if isinstance(opt_box, str) and opt_box.isdigit():
            return opt_box
    except Exception:
        pass

    if coordinator and coordinator.data and isinstance(coordinator.data, dict):
        return next(
            (str(k) for k in coordinator.data.keys() if str(k).isdigit()),
            None,
        )
    return None


async def _init_mode_tracker(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    service_shield: Any,
) -> None:
    """Start the shield's mode transition tracker (mode_reaction_time).

    It used to be created inside the cloud notification manager, which is
    skipped when data are local; once startup waited for local telemetry
    (no stale cloud fetch), the tracker never started and the reaction time
    sensor stayed unknown. It depends only on the shield and the box id.
    """
    if not service_shield or getattr(service_shield, "mode_tracker", None):
        return
    device_id = _resolve_entry_box_id(entry, coordinator)
    if not device_id:
        _LOGGER.debug("Mode Transition Tracker: box id unknown, not started")
        return
    try:
        from .shield.core import ModeTransitionTracker

        service_shield.mode_tracker = ModeTransitionTracker(hass, device_id)
        await service_shield.mode_tracker.async_setup()
        # The reaction time sensor was added before this history arrived.
        service_shield._notify_state_change()
        _LOGGER.info("Mode Transition Tracker inicializován pro box %s", device_id)
    except Exception as tracker_error:
        _LOGGER.warning("Failed to initialize Mode Transition Tracker: %s", tracker_error)


async def _init_notification_manager(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    session_manager: Any,
) -> Any | None:
    enable_cloud_notifications = entry.options.get("enable_cloud_notifications", True)
    cloud_active = (
        get_data_source_state(hass, entry.entry_id).effective_mode
        == DATA_SOURCE_CLOUD_ONLY
    )
    if not enable_cloud_notifications or not cloud_active:
        _LOGGER.debug(
            "Cloud notifications disabled or cloud not active - skipping notification manager"
        )
        return None

    try:
        _LOGGER.debug("Initializing notification manager...")
        from .core.oig_cloud_notification import OigNotificationManager

        _LOGGER.debug("Using API object: %s", type(session_manager.api))
        _LOGGER.debug(
            "API has get_notifications: %s",
            hasattr(session_manager.api, "get_notifications"),
        )

        manager = OigNotificationManager(
            hass, session_manager.api, "https://portal.oigpower.cz/"
        )

        device_id = _resolve_entry_box_id(entry, coordinator)
        if not device_id:
            _LOGGER.warning(
                "No device data available, notification manager not initialized"
            )
            return None

        manager.set_device_id(device_id)
        _LOGGER.debug("Set notification manager device_id to: %s", device_id)

        try:
            await manager.update_from_api()
            _LOGGER.debug("Initial notification data loaded successfully")
        except Exception as fetch_error:
            _LOGGER.warning(
                "Failed to fetch initial notifications (API endpoint may not exist): %s",
                fetch_error,
            )

        coordinator.notification_manager = manager
        _LOGGER.info(
            "Notification manager created and attached to coordinator (may not have data yet)"
        )
        return manager
    except Exception as err:
        _LOGGER.warning(
            "Failed to setup notification manager (API may not be available): %s", err
        )
        return None


def _init_solar_forecast(entry: ConfigEntry) -> Any | None:
    if not entry.options.get("enable_solar_forecast", False):
        return None

    try:
        _LOGGER.debug("Initializing solar forecast functionality")
        return {"enabled": True, "config": entry.options}
    except Exception as err:
        _LOGGER.error("Chyba při inicializaci solární předpovědi: %s", err)
        return {"enabled": False, "error": str(err)}


def _build_analytics_device_info(
    entry: ConfigEntry, coordinator: OigCloudCoordinator
) -> Dict[str, Any]:
    box_id_for_devices: str | None
    try:
        from .entities.base_sensor import resolve_box_id

        box_id_for_devices = resolve_box_id(coordinator)
    except Exception:
        option_box_id = entry.options.get("box_id")
        box_id_for_devices = option_box_id if isinstance(option_box_id, str) else None
    if not (isinstance(box_id_for_devices, str) and box_id_for_devices.isdigit()):
        box_id_for_devices = "unknown"

    return {
        "identifiers": {(DOMAIN, f"{box_id_for_devices}_analytics")},
        "name": f"Analytics & Predictions {box_id_for_devices}",
        "manufacturer": "OIG",
        "model": "Analytics Module",
        "entry_type": "service",
    }


def _init_ote_api(entry: ConfigEntry) -> Any | None:
    if not entry.options.get("enable_pricing", False):
        _LOGGER.debug("Pricing disabled - skipping OTE API initialization")
        return None

    try:
        _LOGGER.debug("Initializing OTE API for spot prices")
        from .api.ote_api import OteApi

        ote_api = OteApi()
        _LOGGER.info("OTE API successfully initialized")
        return ote_api
    except Exception as err:
        _LOGGER.error("Failed to initialize OTE API: %s", err)
        return None


async def _run_boiler_migration(hass: HomeAssistant, entry: ConfigEntry) -> None:
    try:
        from .boiler.migration import async_migrate_boiler_entry

        result = await async_migrate_boiler_entry(hass, entry)
        if result.repair_required:
            _LOGGER.warning(
                "Boiler migration disabled automation for %s/%s; repair required",
                result.entry_id,
                result.box_id,
            )
    except Exception as err:
        _LOGGER.warning("Boiler migration check failed: %s", err, exc_info=True)


async def _init_boiler_coordinator(
    hass: HomeAssistant, entry: ConfigEntry
) -> Any | None:
    if not entry.options.get("enable_boiler", False):
        _LOGGER.debug("Boiler module disabled")
        return None

    try:
        _LOGGER.debug("Initializing Boiler module")
        from .boiler.coordinator import BoilerCoordinator

        boiler_config = {**entry.data, **entry.options}
        box_id = entry.options.get("box_id")
        if isinstance(box_id, str) and box_id.isdigit():
            boiler_config["box_id"] = box_id
        coordinator = BoilerCoordinator(hass, boiler_config, entry_id=entry.entry_id)

        if getattr(hass, "loop", None) is None:
            await coordinator.async_config_entry_first_refresh()
        else:
            hass.async_create_task(coordinator.async_config_entry_first_refresh())

        _LOGGER.info("Boiler coordinator successfully initialized")
        return coordinator
    except Exception as err:
        _LOGGER.error("Failed to initialize Boiler coordinator: %s", err)
        return None


async def _init_boiler_runtime(
    hass: HomeAssistant, entry: ConfigEntry
) -> Any | None:
    if not entry.options.get("enable_boiler", False):
        return None

    try:
        from .boiler.runtime import create_boiler_runtime

        boiler_coordinator = hass.data[DOMAIN][entry.entry_id].get("boiler_coordinator")
        if not boiler_coordinator:
            return None

        box_id = entry.options.get("box_id")
        if not (isinstance(box_id, str) and box_id.isdigit()):
            box_id = getattr(boiler_coordinator, "box_id", None)
        if not (isinstance(box_id, str) and box_id.isdigit()):
            return None

        runtime = create_boiler_runtime(hass, boiler_coordinator, entry.entry_id, box_id)
        _LOGGER.info("Boiler runtime created for entry %s box %s", entry.entry_id, box_id)
        return runtime
    except Exception as err:
        _LOGGER.error("Failed to initialize Boiler runtime: %s", err)
        return None


async def _init_ev_runtime(hass: HomeAssistant, entry: ConfigEntry) -> Any | None:
    """The car's runtime: entities, learned profile, last plan (ev/runtime.py)."""
    from .const import CONF_ENABLE_EV, KEY_EV_RUNTIME

    if not entry.options.get(CONF_ENABLE_EV, False):
        return None
    try:
        from .ev.runtime import EvRuntime

        runtime = EvRuntime(hass, entry.entry_id, entry.options)
        hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})[KEY_EV_RUNTIME] = runtime
        # The profile reads statistics: start_background inside async_start,
        # so setup does not wait for the database.
        await runtime.async_start()
        _LOGGER.info("EV runtime created for entry %s", entry.entry_id)
        return runtime
    except Exception as err:
        _LOGGER.error("Failed to initialize EV runtime: %s", err)
        return None


async def _teardown_ev_runtime(hass: HomeAssistant, entry: ConfigEntry) -> None:
    from .const import KEY_EV_RUNTIME

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    runtime = entry_data.pop(KEY_EV_RUNTIME, None) if isinstance(entry_data, dict) else None
    if runtime is None:
        return
    try:
        await runtime.async_stop()
    except Exception as err:
        _LOGGER.debug("EV runtime stop failed: %s", err)


async def _teardown_boiler_runtime(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    try:
        from .boiler.runtime import destroy_boiler_runtime, get_boiler_runtime

        box_id = entry.options.get("box_id")
        if not (isinstance(box_id, str) and box_id.isdigit()):
            return
        runtime = get_boiler_runtime(hass, entry.entry_id, box_id)
        if runtime is None:
            return
        try:
            await runtime.async_unload()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning(
                "Boiler runtime unload failed for entry %s box %s (error_class=%s)",
                entry.entry_id,
                box_id,
                err.__class__.__name__,
            )
        destroy_boiler_runtime(hass, entry.entry_id, box_id)
        _LOGGER.debug("Boiler runtime destroyed for entry %s box %s", entry.entry_id, box_id)
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.warning(
            "Boiler runtime teardown failed for entry %s (error_class=%s)",
            getattr(entry, "entry_id", "?"),
            err.__class__.__name__,
        )


async def _init_balancing_manager(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    battery_prediction_enabled: bool,
) -> Any | None:
    balancing_enabled = entry.options.get("balancing_enabled", True)
    if balancing_enabled and not battery_prediction_enabled:
        _LOGGER.info("oig_cloud: balancing disabled because battery prediction is off")
        balancing_enabled = False
    _LOGGER.info("oig_cloud: balancing_enabled=%s", balancing_enabled)

    if not balancing_enabled:
        _LOGGER.info("oig_cloud: BalancingManager disabled via config options")
        return None
    if BalancingManager is None:
        _LOGGER.warning("oig_cloud: BalancingManager not available (import failed)")
        return None

    try:
        _LOGGER.info("oig_cloud: Initializing BalancingManager")
        box_id = _resolve_entry_box_id(entry, coordinator)
        if not box_id:
            _LOGGER.warning("oig_cloud: No box_id available for BalancingManager")
            return None

        storage_path = hass.config.path(".storage")
        balancing_manager = BalancingManager(hass, box_id, storage_path, entry)
        await balancing_manager.async_setup()
        _LOGGER.info("oig_cloud: BalancingManager successfully initialized")

        from datetime import timedelta
        from homeassistant.helpers.event import async_call_later, async_track_time_interval

        async def update_balancing(_now: Any) -> None:
            _LOGGER.debug("BalancingManager: periodic check_balancing()")
            try:
                await balancing_manager.check_balancing()
            except Exception as err:
                _LOGGER.error("Error checking balancing: %s", err, exc_info=True)

        entry.async_on_unload(
            async_track_time_interval(
                hass, update_balancing, timedelta(minutes=30)
            )
        )

        async def initial_balancing_check(_now: Any) -> None:
            _LOGGER.debug("BalancingManager: initial check_balancing()")
            try:
                result = await balancing_manager.check_balancing()
                if result:
                    _LOGGER.info("✅ Initial check created plan: %s", result.mode.name)
                else:
                    _LOGGER.debug("Initial check: no plan needed yet")
            except Exception as err:
                _LOGGER.error(
                    "Error in initial balancing check: %s", err, exc_info=True
                )

        async_call_later(hass, 120, initial_balancing_check)
        return balancing_manager
    except Exception as err:
        _LOGGER.error(
            "oig_cloud: Failed to initialize BalancingManager: %s",
            err,
            exc_info=True,
        )
        return None


def _init_telemetry_store(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: OigCloudCoordinator
) -> Any | None:
    try:
        from .core.telemetry_store import TelemetryStore
        from .entities.base_sensor import resolve_box_id

        store_box_id = entry.options.get("box_id") or entry.data.get("box_id")
        if not (isinstance(store_box_id, str) and store_box_id.isdigit()):
            store_box_id = resolve_box_id(coordinator)
        if isinstance(store_box_id, str) and store_box_id.isdigit():
            telemetry_store = TelemetryStore(hass, box_id=store_box_id)
            setattr(coordinator, "telemetry_store", telemetry_store)
            return telemetry_store
    except Exception:
        return None
    return None


async def _start_data_source_controller(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    telemetry_store: Any | None,
) -> Any | None:
    try:
        data_source_controller = DataSourceController(
            hass,
            entry,
            coordinator,
            telemetry_store=telemetry_store,
        )
        await data_source_controller.async_start()
        return data_source_controller
    except Exception as err:
        _LOGGER.warning("DataSourceController start failed (non-critical): %s", err)
        return None


# How often startup re-checks whether the proxy's MQTT entities have arrived.
# It only bounds detection latency; the total wait is the startup_grace_seconds
# option. One second keeps the wait at most a second longer than needed.
_STARTUP_LOCAL_POLL_S = 1.0


def _entry_still_loaded(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """False once the entry was unloaded (e.g. reload after saving options)."""
    return entry.entry_id in hass.data.get(DOMAIN, {})


async def _wait_for_local_telemetry(
    hass: HomeAssistant, entry: ConfigEntry, state: DataSourceState
) -> DataSourceState:
    """Give the proxy's MQTT entities time to appear before falling back to cloud.

    At HA startup the proxy entities are restored only after MQTT connects, a few
    seconds after this integration starts. Evaluated that early, a local-mode entry
    looks like cloud fallback, and fetching the cloud payload then publishes
    whatever the portal last saw: on 2026-11-05 a stale "Home UPS" for 5-7 s after
    every restart. Wait up to the startup_grace_seconds option for local data.
    """
    if state.effective_mode != DATA_SOURCE_CLOUD_ONLY:
        return state
    if get_configured_mode(entry) == DATA_SOURCE_CLOUD_ONLY:
        return state

    try:
        timeout_s = float(entry.options.get("startup_grace_seconds", 30))
    except (TypeError, ValueError):
        timeout_s = 30.0

    waited = 0.0
    while waited < timeout_s:
        await asyncio.sleep(_STARTUP_LOCAL_POLL_S)
        waited += _STARTUP_LOCAL_POLL_S
        if not _entry_still_loaded(hass, entry):
            return state
        state = init_data_source_state(hass, entry)
        if state.effective_mode != DATA_SOURCE_CLOUD_ONLY:
            _LOGGER.info(
                "Background startup: local telemetry ready after %.0fs, skipping cloud refresh",
                waited,
            )
            return state

    _LOGGER.info(
        "Background startup: no local telemetry within %.0fs (%s), using cloud",
        timeout_s,
        state.reason,
    )
    return state


def _wire_balancing_forecast_sensor(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    balancing_manager: Any,
) -> None:
    forecast_sensors = hass.data[DOMAIN][entry.entry_id].get("battery_forecast_sensors")
    if not isinstance(forecast_sensors, list) or not forecast_sensors:
        return
    try:
        balancing_manager.set_forecast_sensor(forecast_sensors[0])
        balancing_manager.set_coordinator(coordinator)
    except Exception as err:
        _LOGGER.debug(
            "Deferred BalancingManager forecast sensor wiring failed: %s",
            err,
        )


async def _complete_entry_startup(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    session_manager: Any,
    service_shield: Any | None,
    telemetry_store: Any | None,
    battery_prediction_enabled: bool,
) -> None:
    try:
        state = await _wait_for_local_telemetry(
            hass, entry, get_data_source_state(hass, entry.entry_id)
        )
        if not _entry_still_loaded(hass, entry):
            _LOGGER.info("Background startup: entry %s was unloaded, stopping", entry.entry_id)
            return
        should_check_cloud_now = state.effective_mode == DATA_SOURCE_CLOUD_ONLY

        if should_check_cloud_now:
            _LOGGER.info("Background startup: ensuring cloud auth and live-data access")
            await session_manager._ensure_auth()
            await _ensure_live_data_enabled(session_manager.api)
            if hasattr(coordinator, "async_refresh"):
                await coordinator.async_refresh()
            else:
                await coordinator.async_config_entry_first_refresh()

        await _init_mode_tracker(hass, entry, coordinator, service_shield)

        notification_manager = await _init_notification_manager(
            hass, entry, coordinator, session_manager
        )
        hass.data[DOMAIN][entry.entry_id]["notification_manager"] = notification_manager

        balancing_manager = await _init_balancing_manager(
            hass, entry, coordinator, battery_prediction_enabled
        )
        hass.data[DOMAIN][entry.entry_id]["balancing_manager"] = balancing_manager
        if balancing_manager:
            _wire_balancing_forecast_sensor(hass, entry, coordinator, balancing_manager)

        data_source_controller = await _start_data_source_controller(
            hass, entry, coordinator, telemetry_store
        )
        if data_source_controller:
            hass.data[DOMAIN][entry.entry_id][
                "data_source_controller"
            ] = data_source_controller

        _LOGGER.info("Background startup completion finished for entry %s", entry.entry_id)
    except Exception as err:
        _LOGGER.warning(
            "Background startup completion failed for entry %s: %s",
            entry.entry_id,
            err,
            exc_info=True,
        )


async def _schedule_entry_startup_completion(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    session_manager: Any,
    service_shield: Any | None,
    telemetry_store: Any | None,
    battery_prediction_enabled: bool,
) -> None:
    coro = _complete_entry_startup(
        hass,
        entry,
        coordinator,
        session_manager,
        service_shield,
        telemetry_store,
        battery_prediction_enabled,
    )

    if getattr(hass, "loop", None) is None:
        await coro
        return

    start_background(hass, coro, "oig_cloud_entry_startup_completion")


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:  # noqa: C901
    """Set up OIG Cloud from a config entry."""
    _LOGGER.info("oig_cloud: async_setup_entry started for entry_id=%s", entry.entry_id)
    phases: Dict[str, float] = {}
    phase_start = time.perf_counter()

    def _mark(phase: str) -> None:
        nonlocal phase_start
        now = time.perf_counter()
        phases[phase] = round((now - phase_start) * 1000)
        phase_start = now

    _LOGGER.info("Setting up OIG Cloud entry: %s", entry.title)
    _LOGGER.debug("Config data keys: %s", list(entry.data.keys()))
    _LOGGER.debug("Config options keys: %s", list(entry.options.keys()))

    from .config.solar_key_store import (
        INITIAL_CREDENTIALS_TOKEN_FIELD,
        async_activate_initial_credentials,
        async_cleanup_initial_credentials,
    )

    try:
        await async_cleanup_initial_credentials(hass)
    except Exception as err:
        _LOGGER.warning(
            "Solar initial credential cleanup failed (%s)",
            type(err).__name__,
        )

    if INITIAL_CREDENTIALS_TOKEN_FIELD in entry.options:
        if not await async_activate_initial_credentials(hass, entry):
            _LOGGER.error(
                "Solar initial credential claim is unavailable for entry %s",
                entry.entry_id,
            )
            return False

    # Inject defaults for new planner/autonomy options so legacy setups keep working
    await _ensure_planner_option_defaults(hass, entry)
    _ensure_data_source_option_defaults(hass, entry)
    _migrate_enable_spot_prices_option(hass, entry)
    promote_blank_enum_defaults(hass, entry)

    # POZN: Automatická migrace entity/device registry při startu je riziková (může mazat/rozbíjet entity).
    # Pokud je potřeba cleanup/migrace, dělejme ji explicitně (script / servis), ne automaticky v setupu.

    # Initialize data source state early so coordinator setup can respect local/hybrid modes.
    # Also try to infer box_id from local entities so local mapping works without cloud.
    _init_entry_storage(hass, entry)
    init_data_source_state(hass, entry)
    _maybe_persist_box_id_from_proxy_or_local(hass, entry)
    _migrate_legacy_credentials_from_options(hass, entry)
    await _run_boiler_migration(hass, entry)
    _mark("prepare")

    service_shield = await _start_service_shield(hass, entry)

    try:
        (
            username,
            password,
            no_telemetry,
            standard_scan_interval,
            extended_scan_interval,
        ) = _load_entry_auth_config(entry)

        if not username or not password:
            _LOGGER.error("Username or password is missing from configuration")
            raise ConfigEntryAuthFailed("Missing credentials")

        _LOGGER.debug("Telemetry handled by the shared entry emitter")

        from .shared.emitter import async_setup_entry_telemetry

        await async_setup_entry_telemetry(hass, entry)
        _mark("telemetry")

        coordinator, session_manager = await _init_session_manager_and_coordinator(
            hass,
            entry,
            username,
            password,
            no_telemetry,
            standard_scan_interval,
            extended_scan_interval,
        )

        notification_manager = None

        solar_forecast = _init_solar_forecast(entry)

        # **OPRAVA: Správné nastavení statistics pro reload**
        statistics_enabled = entry.options.get("enable_statistics", True)
        _LOGGER.debug("Statistics enabled: %s", statistics_enabled)

        analytics_device_info = _build_analytics_device_info(entry, coordinator)

        ote_api = _init_ote_api(entry)
        boiler_coordinator = await _init_boiler_coordinator(hass, entry)
        hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})["boiler_coordinator"] = boiler_coordinator
        boiler_runtime = await _init_boiler_runtime(hass, entry)
        _ = boiler_runtime
        await _init_ev_runtime(hass, entry)

        # NOVÉ: Podmíněné nastavení dashboard podle konfigurace
        dashboard_enabled = entry.options.get(
            "enable_dashboard", False
        )  # OPRAVA: default False místo True
        # OPRAVA: Dashboard registrujeme AŽ PO vytvoření senzorů

        battery_prediction_enabled = entry.options.get(
            "enable_battery_prediction", False
        )
        balancing_manager = None

        telemetry_store = _init_telemetry_store(hass, entry, coordinator)

        entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
        entry_data.update({
            "coordinator": coordinator,
            "session_manager": session_manager,  # NOVÉ: Uložit session manager
            "notification_manager": notification_manager,
            "data_source_controller": None,
            "data_source_state": get_data_source_state(hass, entry.entry_id),
            "telemetry_store": telemetry_store,
            "solar_forecast": solar_forecast,
            "statistics_enabled": statistics_enabled,
            "analytics_device_info": analytics_device_info,
            "service_shield": service_shield,
            "ote_api": ote_api,
            "boiler_coordinator": boiler_coordinator,  # NOVÉ: Boiler coordinator
            "balancing_manager": balancing_manager,  # PHASE 3: Refactored Balancing Manager
            "dashboard_enabled": dashboard_enabled,  # NOVÉ: stav dashboard
            "config": {
                "enable_statistics": statistics_enabled,
                "enable_pricing": entry.options.get("enable_pricing", False),
                "enable_boiler": entry.options.get("enable_boiler", False),  # NOVÉ
                "enable_dashboard": dashboard_enabled,  # NOVÉ
            },
        })

        _setup_service_shield_data(hass, entry, coordinator, service_shield)

        # POZN: Plná migrace/cleanup device registry je riziková (může rozbít entity).
        # Děláme jen bezpečný úklid prázdných zařízení s neplatným box_id (např. spot_prices/unknown).

        # Vždy registrovat sensor + switch platform
        _mark("coordinators")
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _mark("platforms")

        # Child devices (analytics/boiler/shield) can only be linked to the box
        # device once they exist, i.e. after the platforms created them. See
        # shared/device_links.py for why the link no longer travels in DeviceInfo.
        try:
            from .shared.device_links import async_link_child_devices

            link_box_id = str(
                (hass.data[DOMAIN][entry.entry_id].get("box_id") or "")
                or (entry.options.get("box_id") or "")
            ).strip()
            if link_box_id.isdigit():
                async_link_child_devices(hass, link_box_id, entry.entry_id)
        except Exception:  # noqa: BLE001 — a cosmetic link must never break setup
            _LOGGER.debug("Linking child devices failed", exc_info=True)

        # Hourly AI evaluation — OPTIONAL. Started right after the platforms so a
        # later setup step cannot skip it; self-schedules and no-ops when AI is
        # not configured; must NEVER break integration setup.
        try:
            from .ai_eval.coordinator import async_setup_ai_eval

            ai_eval_coordinator = await async_setup_ai_eval(hass, entry)
            hass.data[DOMAIN][entry.entry_id]["ai_eval_coordinator"] = ai_eval_coordinator
            entry.async_on_unload(ai_eval_coordinator.async_shutdown)
        except Exception:  # noqa: BLE001 — optional feature, isolate all failures
            _LOGGER.exception("AI eval coordinator setup failed (optional feature)")

        # Targeted cleanup for stale/invalid devices (e.g., 'spot_prices', 'unknown')
        # that can be left behind after unique_id/device_id stabilization.
        await _schedule_invalid_device_cleanup(hass, entry)

        # HA 2026.11 Marketplace: a stale psimsa/oig_cloud record taken over
        # from HACS blocks every update of this integration.
        try:
            from .shared.marketplace_release import async_schedule_release

            async_schedule_release(hass)
        except Exception as err:  # noqa: BLE001 - never break setup over it
            _LOGGER.debug("Marketplace release not scheduled: %s", err)

        await _sync_dashboard_panel(hass, entry, dashboard_enabled)

        # Přidáme listener pro změny konfigurace - OPRAVEN callback na async funkci
        entry.async_on_unload(entry.add_update_listener(async_update_options))

        await _register_entry_services(hass, entry, service_shield)
        _register_api_endpoints(hass, boiler_coordinator)

        _setup_service_shield_monitoring(hass, entry, service_shield)

        await _schedule_entry_startup_completion(
            hass,
            entry,
            coordinator,
            session_manager,
            service_shield,
            telemetry_store,
            battery_prediction_enabled,
        )
        _mark("services")
        _LOGGER.info("OIG Cloud setup took (ms): %s", phases)

        # OPRAVA: ODSTRANĚNÍ duplicitní registrace služeb - způsobovala přepsání správného schématu
        # Služby se už registrovaly výše v async_setup_entry_services_with_shield
        # await services.async_setup_services(hass)  # ODSTRANĚNO
        # await services.async_setup_entry_services(hass, entry)  # ODSTRANĚNO

        _LOGGER.debug("OIG Cloud integration setup complete")
        return True

    except OigCloudAuthError as e:
        _LOGGER.error("Authentication failed during OIG Cloud setup: %s", e)
        raise ConfigEntryAuthFailed("Authentication failed") from e
    except ConfigEntryAuthFailed:
        raise
    except Exception as e:
        _LOGGER.error("Error initializing OIG Cloud: %s", e, exc_info=True)
        raise ConfigEntryNotReady(f"Error initializing OIG Cloud: {e}") from e


def _setup_service_shield_data(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: OigCloudCoordinator,
    service_shield: Any | None,
) -> None:
    if not service_shield:
        return

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    telemetry_state = entry_data.get("telemetry")
    telemetry_emitter = None
    if isinstance(telemetry_state, dict):
        telemetry_emitter = telemetry_state.get("emitter")
    if hasattr(service_shield, "bind_telemetry_emitter"):
        service_shield.bind_telemetry_emitter(telemetry_emitter)

    # Vytvoříme globální odkaz na ServiceShield pro senzory
    hass.data[DOMAIN]["shield"] = service_shield

    # Vytvoříme device info pro ServiceShield (per-box service device)
    shield_box_id: str | None
    try:
        from .entities.base_sensor import resolve_box_id

        shield_box_id = resolve_box_id(coordinator)
    except Exception:
        option_box_id = entry.options.get("box_id")
        shield_box_id = option_box_id if isinstance(option_box_id, str) else None
    if not (isinstance(shield_box_id, str) and shield_box_id.isdigit()):
        shield_box_id = "unknown"
    shield_device_info = {
        "identifiers": {(DOMAIN, f"{shield_box_id}_shield")},
        "name": f"ServiceShield {shield_box_id}",
        "manufacturer": "OIG",
        "model": "Shield",
        "entry_type": "service",
    }
    hass.data[DOMAIN][entry.entry_id]["shield_device_info"] = shield_device_info

    _LOGGER.debug("ServiceShield data prepared for sensors")
    _LOGGER.info("ServiceShield status: %s", service_shield.get_shield_status())
    _LOGGER.info("ServiceShield queue info: %s", service_shield.get_queue_info())


async def _sync_dashboard_panel(
    hass: HomeAssistant, entry: ConfigEntry, enabled: bool
) -> None:
    if enabled:
        await _setup_frontend_panel(hass, entry)
        _LOGGER.info("OIG Cloud Dashboard panel enabled and registered")
    else:
        await _remove_frontend_panel(hass, entry)
        _LOGGER.info("OIG Cloud Dashboard panel disabled - panel not registered")


async def _register_entry_services(
    hass: HomeAssistant, entry: ConfigEntry, service_shield: Any | None
) -> None:
    # Async importy pro vyhnání se blokování event loopu
    from .services import (
        async_setup_entry_services_with_shield,
        async_setup_services,
    )

    # Setup základních služeb — async_setup_services je idempotentní
    # (_register_service_if_missing), takže se volá vždy; dřívější guard
    # `len(hass.data[DOMAIN]) == 1` přestal platit, jakmile si jiné části
    # integrace odloží data dřív, a základní služby se pak neregistrovaly.
    await async_setup_services(hass)
    _register_migration_restore_service(hass)

    # Setup entry-specific služeb s shield ochranou
    await async_setup_entry_services_with_shield(hass, entry, service_shield)
    await _setup_battery_export(hass, entry)


async def _setup_battery_export(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Own the battery export window of this entry (needed for its automatic end)."""
    try:
        box_id = entry.options.get("box_id")
        if not (isinstance(box_id, str) and box_id.isdigit()):
            return
        from .control.battery_export import BatteryExportManager

        manager = BatteryExportManager(hass, entry, box_id)
        await manager.async_setup()
        hass.data[DOMAIN].setdefault(entry.entry_id, {})["battery_export"] = manager
        entry.async_on_unload(manager.unload)
    except Exception as err:
        _LOGGER.warning("Battery export manager setup failed: %s", err)


def _register_api_endpoints(hass: HomeAssistant, boiler_coordinator: Any | None) -> None:
    # NOVÉ: Registrace HTTP API endpointů pro boiler
    if boiler_coordinator:
        from .boiler.api_views import register_boiler_api_views

        register_boiler_api_views(hass)
        _LOGGER.info("Boiler API endpoints registered")

    # NOVÉ: Registrace Planning API endpointů
    from .api.planning_api import setup_planning_api_views

    setup_planning_api_views(hass)
    _LOGGER.info("Planning API endpoints registered")

    # NOVÉ: Registrace OIG Cloud REST API endpointů pro heavy data
    # (timeline, spot prices, analytics)
    try:
        from .api.ha_rest_api import setup_api_endpoints

        setup_api_endpoints(hass)
        _LOGGER.info("✅ OIG Cloud REST API endpoints registered successfully")
    except Exception as e:
        _LOGGER.error(
            "Failed to register OIG Cloud REST API endpoints: %s",
            e,
            exc_info=True,
        )
        # Pokračujeme i bez API - senzory budou fungovat s attributes


def _setup_service_shield_monitoring(
    hass: HomeAssistant, entry: ConfigEntry, service_shield: Any | None
) -> None:
    if not service_shield:
        _LOGGER.warning("ServiceShield není dostupný - služby nebudou chráněny")
        return

    _LOGGER.info("ServiceShield je aktivní a připravený na interceptování služeb")
    _LOGGER.debug("ServiceShield pending: %s", len(service_shield.pending))
    _LOGGER.debug("ServiceShield queue: %s", len(service_shield.queue))
    _LOGGER.debug("ServiceShield running: %s", service_shield.running)
    _LOGGER.debug("Ověřuji, že ServiceShield monitoring běží...")

    async def test_shield_monitoring(_now: Any) -> None:
        await asyncio.sleep(0)
        status = service_shield.get_shield_status()
        queue_info = service_shield.get_queue_info()
        _LOGGER.debug(
            "[OIG Shield] Test monitoring tick - pending: %s, queue: %s, running: %s",
            len(service_shield.pending),
            len(service_shield.queue),
            service_shield.running,
        )
        _LOGGER.debug("[OIG Shield] Status: %s", status)
        _LOGGER.debug("[OIG Shield] Queue info: %s", queue_info)

        if service_shield.telemetry_handler:
            _LOGGER.debug("[OIG Shield] Telemetry handler je aktivní")
            if hasattr(service_shield, "_log_telemetry"):
                _LOGGER.debug("[OIG Shield] Telemetry logging metoda je dostupná")
        else:
            _LOGGER.debug("[OIG Shield] Telemetry handler není aktivní")

    from datetime import timedelta

    from homeassistant.helpers.event import async_track_time_interval

    entry.async_on_unload(
        async_track_time_interval(hass, test_shield_monitoring, timedelta(seconds=30))
    )

    # StatisticsStore periodic flush (low-power optimalization)
    async def flush_statistics_store(_now: Any) -> None:
        await asyncio.sleep(0)
        try:
            from .shared.statistics_storage import StatisticsStore
            stats_store = StatisticsStore.get_instance(hass)
            if stats_store:
                await stats_store.save_all()
                _LOGGER.debug("[STATS] Periodic flush completed")
        except Exception as err:
            _LOGGER.debug("StatisticsStore periodic flush failed: %s", err)

    entry.async_on_unload(
        async_track_time_interval(hass, flush_statistics_store, timedelta(minutes=10))
    )


async def async_unload_entry(
    hass: HomeAssistant, entry: config_entries.ConfigEntry
) -> bool:
    """Unload a config entry."""
    # Odebrání dashboard panelu při unload
    await _remove_frontend_panel(hass, entry)

    if DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
        entry_data = hass.data[DOMAIN][entry.entry_id]

        service_shield = entry_data.get("service_shield")
        if service_shield and hasattr(service_shield, "cleanup"):
            try:
                await service_shield.cleanup()
            except (Exception, asyncio.CancelledError) as err:
                # B-fix: ServiceShield.cleanup() re-raises CancelledError when it
                # cancels its own check_task — that is NOT the current task being
                # cancelled, just our own cleanup finishing. Left uncaught it used
                # to blow past this except Exception, abort the whole unload, and
                # (per HA's ConfigEntries.async_reload) permanently skip the
                # matching async_setup_entry — the module toggle would never
                # recreate its entities without a full HA restart.
                _LOGGER.debug("ServiceShield cleanup failed: %s", err)

        data_source_controller = hass.data[DOMAIN][entry.entry_id].get(
            "data_source_controller"
        )
        if data_source_controller:
            try:
                await data_source_controller.async_stop()
            except Exception as err:
                _LOGGER.debug("DataSourceController stop failed: %s", err)

        await _teardown_boiler_runtime(hass, entry)
        await _teardown_ev_runtime(hass, entry)

        boiler_coordinator = entry_data.get("boiler_coordinator")
        if boiler_coordinator and hasattr(boiler_coordinator, "async_shutdown"):
            try:
                await boiler_coordinator.async_shutdown()
            except (Exception, asyncio.CancelledError) as err:
                _LOGGER.debug("BoilerCoordinator shutdown failed: %s", err)

        # H4: the MAIN coordinator owns self-re-arming timers (hourly OTE
        # fallback + point-in-time spot updates) — shut it down too, otherwise
        # those callbacks fire against a dead coordinator and accumulate.
        main_coordinator = entry_data.get("coordinator")
        if main_coordinator and hasattr(main_coordinator, "async_shutdown"):
            try:
                await main_coordinator.async_shutdown()
            except (Exception, asyncio.CancelledError) as err:
                # B-fix: same self-cancellation re-raise as ServiceShield above —
                # async_shutdown() cancels its own _spot_retry_task /
                # _battery_forecast_task and re-raises CancelledError from
                # awaiting them. Must not abort the unload sequence.
                _LOGGER.debug("Coordinator shutdown failed: %s", err)

        from .shared.emitter import async_shutdown_entry_telemetry

        try:
            await async_shutdown_entry_telemetry(hass, entry)
        except (Exception, asyncio.CancelledError) as err:
            _LOGGER.debug("Telemetry shutdown failed: %s", err)

        from .services import async_unload_services

        try:
            await async_unload_services(hass)
        except (Exception, asyncio.CancelledError) as err:
            _LOGGER.debug("Service unload failed: %s", err)

        session_manager = hass.data[DOMAIN][entry.entry_id].get("session_manager")
        if session_manager:
            _LOGGER.debug("Closing session manager")
            try:
                await session_manager.close()
            except (Exception, asyncio.CancelledError) as err:
                _LOGGER.debug("Session manager close failed: %s", err)

    # M17: unload BOTH forwarded platforms (setup forwards sensor + switch).
    # B-fix: unload each platform independently — async_unload_platforms()
    # gathers all platforms at once, so one platform raising (or returning
    # False) used to abort the whole call. HA's ConfigEntries.async_reload()
    # treats any unload failure as terminal and never calls async_setup_entry
    # again, so a single bad platform unload permanently blocked entities from
    # being recreated on a module re-enable (only a full HA restart, which
    # calls async_setup_entry directly, could heal it).
    platform_unload_ok = True
    for platform in PLATFORMS:
        try:
            ok = await hass.config_entries.async_forward_entry_unload(entry, platform)
            if not ok:
                platform_unload_ok = False
                _LOGGER.warning("Unloading platform %s reported failure", platform)
        except (Exception, asyncio.CancelledError) as err:
            platform_unload_ok = False
            _LOGGER.error(
                "Unloading platform %s raised %s — continuing so setup can still run",
                platform,
                err,
                exc_info=True,
            )

    if platform_unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    # Always report success: a partial platform-unload failure must not stop
    # the caller (HA's async_reload / our own async_reload_entry) from running
    # async_setup_entry again — that is the only thing that recreates entities.
    return True


async def async_remove_entry(
    hass: HomeAssistant, entry: config_entries.ConfigEntry
) -> None:
    """Remove private per-entry stores when the config entry is deleted."""
    from .ai.key_store import AiKeyStore
    from .config.solar_key_store import SolarKeyStore

    await AiKeyStore(hass, entry.entry_id).async_clear()
    try:
        await SolarKeyStore(hass, entry.entry_id).async_clear()
    except AttributeError:
        if hasattr(hass, "data") and hasattr(
            getattr(hass, "config", None), "config_dir"
        ):
            raise


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: Any
) -> bool:
    """Allow removing stale devices created by this integration.

    Home Assistant calls this when the user tries to delete a device from the UI.
    We only allow removing devices that have no entities.
    """
    _ = config_entry
    await asyncio.sleep(0)
    try:
        from homeassistant.helpers import entity_registry as er

        entity_registry = er.async_get(hass)
        if er.async_entries_for_device(entity_registry, device_entry.id):
            return False
        # Allow removal for both current and legacy identifier domains.
        # Legacy versions used separate identifier domains:
        # - "oig_cloud_analytics"
        # - "oig_cloud_shield"
        allowed_domains = {DOMAIN, f"{DOMAIN}_analytics", f"{DOMAIN}_shield"}
        return any(
            identifier[0] in allowed_domains for identifier in device_entry.identifiers
        )
    except Exception as err:
        _LOGGER.debug("Failed to evaluate device removal: %s", err, exc_info=True)
        return False


async def async_reload_entry(
    config_entry: config_entries.ConfigEntry, hass: "HomeAssistant | None" = None
) -> None:
    """Reload config entry."""
    target_hass = hass if hass is not None else getattr(config_entry, "hass", None)
    if target_hass is None:
        return
    await async_unload_entry(target_hass, config_entry)
    await async_setup_entry(target_hass, config_entry)


def _reload_if_telemetry_choice_changed(
    hass: HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    hass_data: dict[str, Any],
    new_options: dict[str, Any],
) -> None:
    """Reload the entry when the telemetry choice differs from the one in use."""
    if new_options.get("_needs_reload"):
        return  # that reload applies the choice as well
    opted_out = is_telemetry_opted_out(config_entry)
    if hass_data.get("telemetry_opted_out", opted_out) == opted_out:
        return
    _LOGGER.info("Telemetry choice changed, reloading entry to apply it")
    hass.async_create_task(hass.config_entries.async_reload(config_entry.entry_id))


async def async_update_options(
    hass: HomeAssistant, config_entry: config_entries.ConfigEntry
) -> None:
    """Update options with dashboard management."""
    hass_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    old_options = hass_data.get("config", {}) or config_entry.options
    new_options = dict(config_entry.options)

    # Kontrola změny dashboard nastavení
    old_dashboard_enabled = old_options.get("enable_dashboard", False)
    new_dashboard_enabled = new_options.get("enable_dashboard", False)

    _LOGGER.debug(
        "Dashboard options update: old=%s, new=%s",
        old_dashboard_enabled,
        new_dashboard_enabled,
    )

    if old_dashboard_enabled != new_dashboard_enabled:
        _LOGGER.info(
            "Dashboard setting changed: %s -> %s",
            old_dashboard_enabled,
            new_dashboard_enabled,
        )

        if new_dashboard_enabled:
            # Zapnutí dashboard
            await _setup_frontend_panel(hass, config_entry)
            _LOGGER.info("Dashboard panel enabled")
        else:
            # Vypnutí dashboard
            await _remove_frontend_panel(hass, config_entry)
            _LOGGER.info("Dashboard panel disabled")

        # Aktualizace dat v hass.data
        if DOMAIN in hass.data and config_entry.entry_id in hass.data[DOMAIN]:
            hass.data[DOMAIN][config_entry.entry_id][
                "dashboard_enabled"
            ] = new_dashboard_enabled
            hass.data[DOMAIN][config_entry.entry_id]["config"][
                "enable_dashboard"
            ] = new_dashboard_enabled
    else:
        # PŘIDÁNO: I když se hodnota nezměnila, ujistíme se že panel není registrován pokud je disabled
        if not new_dashboard_enabled:
            await _remove_frontend_panel(hass, config_entry)
            _LOGGER.debug("Ensuring dashboard panel is not registered (disabled)")

    _reload_if_telemetry_choice_changed(hass, config_entry, hass_data, new_options)

    # Pokud byla označena potřeba reload, proveď ho
    if new_options.get("_needs_reload"):
        reload_reason = new_options.pop("_reload_reason", None) or "unknown"
        new_options.pop("_needs_reload", None)
        _LOGGER.debug(
            "Reload scheduled for entry %s, reason: %s",
            config_entry.entry_id,
            reload_reason,
        )
        hass.config_entries.async_update_entry(config_entry, options=new_options)
        hass.async_create_task(hass.config_entries.async_reload(config_entry.entry_id))
    else:
        hass.config_entries.async_update_entry(config_entry, options=new_options)


def _keep_device_patterns() -> list[str]:
    return [
        "OIG.*Statistics",
        "ČEZ Battery Box",
        "OIG Cloud Home",
        "Analytics & Predictions",
        "ServiceShield",
    ]


def _device_matches_keep_patterns(device_name: str, keep_patterns: list[str]) -> bool:
    if not device_name:
        return False
    return any(pattern in device_name for pattern in keep_patterns)


def _device_matches_remove_regex(device_name: str, keep_patterns: list[str]) -> bool:
    if not device_name:
        return False
    return any(re.search(pattern, device_name) for pattern in keep_patterns)


def _should_keep_device(device: Any, entity_registry: Any, keep_patterns: list[str]) -> bool:
    if _device_matches_keep_patterns(device.name or "", keep_patterns):
        return True
    if _device_matches_remove_regex(device.name or "", keep_patterns):
        return False
    return _device_has_entities(entity_registry, device.id)


async def _cleanup_unused_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Vyčištění nepoužívaných zařízení."""
    await asyncio.sleep(0)
    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        device_registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)

        # Najdeme všechna zařízení pro tuto integraci
        devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)

        devices_to_remove = []
        keep_patterns = _keep_device_patterns()
        for device in devices:
            should_keep = _should_keep_device(device, entity_registry, keep_patterns)

            if not should_keep:
                devices_to_remove.append(device)
                _LOGGER.info(
                    "Marking device for removal: %s (ID: %s)",
                    device.name,
                    device.id,
                )
            else:
                _LOGGER.debug(
                    "Keeping device: %s (ID: %s)", device.name, device.id
                )

        # Smažeme nepoužívaná zařízení
        for device in devices_to_remove:
            try:
                _LOGGER.info(
                    "Removing unused device: %s (ID: %s)", device.name, device.id
                )
                device_registry.async_remove_device(device.id)
            except Exception as e:
                _LOGGER.warning("Error removing device %s: %s", device.id, e)

        if devices_to_remove:
            _LOGGER.info("Removed %s unused devices", len(devices_to_remove))
        else:
            _LOGGER.debug("No unused devices found to remove")
    except Exception as e:
        _LOGGER.warning("Error cleaning up devices: %s", e)
