"""Lifecycle helpers for battery forecast sensor."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
from datetime import datetime, timedelta

from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...ev.backup_guard import car_draw_kw
from ...shared.energy_publisher import EnergyMqttPublisher
from ..data.house_load import backup_ev_power_entity, house_watts
from ..planning import auto_switch as auto_switch_module
from ..planning.energy_telemetry_job import EnergyTelemetryJob, share_energy_data
from ..planning.live_load import handle_live_load_reading, live_load_enabled

_LOGGER = logging.getLogger(__name__)
DATE_FMT = "%Y-%m-%d"


async def async_added_to_hass(sensor) -> None:
    """Pri pridani do HA - restore persistent data."""
    _ensure_storage_helpers(sensor)
    _maybe_start_auto_switch(sensor)
    await _restore_precomputed(sensor)

    last_state = await sensor.async_get_last_state()
    _restore_active_plan(sensor, last_state)
    _LOGGER.debug("Sensor initialized - storage plans will load on-demand via API")

    await _load_daily_archive(sensor)
    await _backfill_daily_archive(sensor)
    _restore_daily_plan_state(sensor, last_state)
    _LOGGER.debug("Historical data will load on-demand via API (not at startup)")

    _schedule_forecast_refresh(sensor)
    _subscribe_profiles(sensor)
    _subscribe_live_load(sensor)
    _maybe_start_energy_telemetry(sensor)
    _schedule_initial_refresh(sensor)
    _schedule_aggregations(sensor)


def _maybe_start_energy_telemetry(sensor) -> None:
    if share_energy_data(sensor):
        # Store and broker work: never hold up setup (start-up performance rule).
        _create_background_task(
            sensor, _async_start_energy_telemetry(sensor), "oig_cloud_energy_telemetry"
        )


def _ensure_storage_helpers(sensor) -> None:
    if not sensor._plans_store and sensor._hass:
        sensor._plans_store = Store(
            sensor._hass,
            version=1,
            key=f"oig_cloud.battery_plans_{sensor._box_id}",
        )
        _LOGGER.info(
            " Retry: Initialized Storage Helper: oig_cloud.battery_plans_%s",
            sensor._box_id,
        )

    if not sensor._precomputed_store and sensor._hass:
        sensor._precomputed_store = Store(
            sensor._hass,
            version=1,
            key=f"oig_cloud.precomputed_data_{sensor._box_id}",
        )
        _LOGGER.info(
            " Retry: Initialized Precomputed Data Storage: oig_cloud.precomputed_data_%s",
            sensor._box_id,
        )


def _maybe_start_auto_switch(sensor) -> None:
    if not auto_switch_module.auto_mode_switch_enabled(sensor):
        return
    auto_switch_module.start_auto_switch_watchdog(sensor)
    if sensor._side_effects_enabled:
        sensor._create_task_threadsafe(
            auto_switch_module.update_auto_switch_schedule, sensor
        )


async def _restore_precomputed(sensor) -> None:
    if not sensor._precomputed_store:
        return  # pragma: no cover
    try:
        precomputed = await sensor._precomputed_store.async_load() or {}
        timeline = precomputed.get("timeline_hybrid")
        last_update = precomputed.get("last_update")
        if isinstance(timeline, list) and timeline:
            sensor._timeline_data = timeline
            setattr(sensor, "_hybrid_timeline", copy.deepcopy(timeline))
            sensor._last_update = _parse_last_update(last_update)
            sensor._data_hash = sensor._calculate_data_hash(sensor._timeline_data)
            sensor.async_write_ha_state()
            _LOGGER.debug(
                "[BatteryForecast] Restored timeline from storage (%d points)",
                len(sensor._timeline_data),
            )
    except Exception as err:
        _LOGGER.debug("[BatteryForecast] Failed to restore precomputed data: %s", err)


def _parse_last_update(last_update: str | None):
    if isinstance(last_update, str) and last_update:
        try:
            parsed = dt_util.parse_datetime(last_update)
            return parsed or datetime.fromisoformat(last_update)
        except Exception:
            return dt_util.now()
    return dt_util.now()  # pragma: no cover


def _restore_active_plan(sensor, last_state) -> None:
    if not last_state or not last_state.attributes:
        return  # pragma: no cover
    if "active_plan_data" not in last_state.attributes:
        return  # pragma: no cover
    try:
        plan_json = last_state.attributes.get("active_plan_data")
        if plan_json:
            sensor._active_charging_plan = json.loads(plan_json)
            sensor._plan_status = last_state.attributes.get("plan_status", "pending")
            if sensor._active_charging_plan:
                _LOGGER.info(
                    " Restored charging plan: requester=%s, status=%s",
                    sensor._active_charging_plan.get("requester", "unknown"),
                    sensor._plan_status,
                )
    except (json.decoder.JSONDecodeError, TypeError) as err:
        _LOGGER.warning("[OIG_CLOUD_WARNING][component=planner][corr=na][run=na] " + "Failed to restore charging plan: %s", err)  # NOSONAR


async def _load_daily_archive(sensor) -> None:
    if not sensor._plans_store:
        return  # pragma: no cover
    try:
        storage_data = await sensor._plans_store.async_load() or {}
        if "daily_archive" in storage_data:
            sensor._daily_plans_archive = storage_data["daily_archive"]
            _LOGGER.info(
                " Restored daily plans archive from storage: %s days",
                len(sensor._daily_plans_archive),
            )
        else:
            _LOGGER.info("No daily archive in storage - will backfill from history")
    except Exception as err:
        _LOGGER.warning("[OIG_CLOUD_WARNING][component=planner][corr=na][run=na] " + "Failed to load daily plans archive from storage: %s", err)


async def _backfill_daily_archive(sensor) -> None:
    if not sensor._plans_store or len(sensor._daily_plans_archive) >= 3:
        return  # pragma: no cover
    try:
        _LOGGER.info(" Backfilling daily plans archive from storage...")
        await sensor._backfill_daily_archive_from_storage()
    except Exception as err:
        _LOGGER.warning("[OIG_CLOUD_WARNING][component=planner][corr=na][run=na] " + "Failed to backfill daily archive: %s", err)


def _restore_daily_plan_state(sensor, last_state) -> None:
    if not last_state or not last_state.attributes:
        return  # pragma: no cover
    if "daily_plan_state" not in last_state.attributes:
        return  # pragma: no cover
    try:
        daily_plan_json = last_state.attributes.get("daily_plan_state")
        if daily_plan_json:
            sensor._daily_plan_state = json.loads(daily_plan_json)
            actual_count = len(sensor._daily_plan_state.get("actual", []))
            _LOGGER.info(
                " Restored daily plan state: date=%s, actual=%s",
                sensor._daily_plan_state.get("date"),
                actual_count,
            )
    except (json.decoder.JSONDecodeError, TypeError) as err:
        _LOGGER.warning("[OIG_CLOUD_WARNING][component=planner][corr=na][run=na] " + "Failed to restore daily plan state: %s", err)


def _schedule_forecast_refresh(sensor) -> None:
    async def _forecast_refresh_job(now):
        _LOGGER.info(" Forecast refresh triggered at %s", now.strftime("%H:%M"))
        try:
            await sensor.async_update()
        except Exception as err:
            _LOGGER.error("[OIG_CLOUD_ERROR][component=planner][corr=na][run=na] " + "Forecast refresh failed: %s", err, exc_info=True)

    for minute in [0, 15, 30, 45]:
        # M8: store the unsub so the listener is removed on entity teardown.
        sensor.async_on_remove(
            async_track_time_change(
                sensor.hass,
                _forecast_refresh_job,
                minute=minute,
                second=30,
            )
        )
    _LOGGER.info(" Scheduled forecast refresh every 15 minutes")


def _live_load_watts(state) -> float | None:
    try:
        value = float(state.state)
    except (AttributeError, TypeError, ValueError):
        return None
    return None if math.isnan(value) else value


def _house_live_watts(sensor, hass, watts: float) -> float:
    """The backup load reading less a car charging on the backup output."""
    options = getattr(getattr(sensor, "_config_entry", None), "options", None) or {}
    if backup_ev_power_entity(options) is None:
        return watts
    return house_watts(watts, car_draw_kw(hass, options))


def _subscribe_live_load(sensor) -> None:
    """Follow the backup load so a jump replans at once (planning.live_load).

    A state listener only: no database work here (start-up performance rule).
    """
    hass = getattr(sensor, "_hass", None) or getattr(sensor, "hass", None)
    if hass is None or not hasattr(hass, "states") or not live_load_enabled(sensor):
        return
    entity_id = f"sensor.oig_{sensor._box_id}_actual_aco_p"
    current = hass.states.get(entity_id)
    watts = _live_load_watts(current) if current is not None else None
    if watts is not None:
        handle_live_load_reading(
            sensor,
            getattr(current, "last_updated", None) or dt_util.now(),
            _house_live_watts(sensor, hass, watts),
        )

    @callback
    def _on_change(event) -> None:
        new_state = event.data.get("new_state")
        reading = _live_load_watts(new_state) if new_state is not None else None
        if reading is None:
            return
        handle_live_load_reading(
            sensor,
            getattr(new_state, "last_updated", None) or dt_util.now(),
            _house_live_watts(sensor, hass, reading),
        )

    sensor.async_on_remove(async_track_state_change_event(hass, [entity_id], _on_change))


async def _async_start_energy_telemetry(sensor):
    """Anonymous energy slots, hourly, with the user's consent only.

    The salt of the install hash is generated once and kept in the install's
    own storage; it never leaves it.
    """
    import secrets

    hass = getattr(sensor, "_hass", None) or getattr(sensor, "hass", None)
    if hass is None or not share_energy_data(sensor):
        return None
    entry_id = getattr(sensor._config_entry, "entry_id", "default")
    store = Store(hass, version=1, key=f"oig_cloud.energy_telemetry_{entry_id}")
    data = await store.async_load() or {}
    salt = data.get("salt") if isinstance(data, dict) else None
    if not isinstance(salt, str) or len(salt) < 32:
        salt = secrets.token_hex(16)
        await store.async_save({"salt": salt})
    publisher = EnergyMqttPublisher(entry_id=str(entry_id))
    if not await publisher.async_start():
        return None
    job = EnergyTelemetryJob(sensor, publisher=publisher, salt=salt)

    async def _tick(now):
        try:
            await job.async_run(now)
        except Exception as err:  # telemetry never breaks the planner
            _LOGGER.debug("Energy telemetry tick failed: %s", err)

    sensor.async_on_remove(async_track_time_change(hass, _tick, minute=7, second=0))

    async def _shutdown() -> None:
        await publisher.async_shutdown()

    sensor.async_on_remove(lambda: hass.async_create_task(_shutdown()))
    return job


def _subscribe_profiles(sensor) -> None:
    async def _on_profiles_updated():
        await asyncio.sleep(0)
        sensor._profiles_dirty = True
        sensor._schedule_forecast_retry(2.0)
        sensor._log_rate_limited(
            "profiles_updated_retry",
            "info",
            " profiles_updated received - scheduling immediate forecast refresh",
            cooldown_s=300.0,
        )

    signal_name = f"oig_cloud_{sensor._box_id}_profiles_updated"
    _LOGGER.debug(" Subscribing to signal: %s", signal_name)
    # M8: store the unsub so the dispatcher connection is removed on teardown.
    sensor.async_on_remove(
        async_dispatcher_connect(sensor.hass, signal_name, _on_profiles_updated)
    )


def _schedule_initial_refresh(sensor) -> None:
    async def _initial_refresh():
        try:
            _LOGGER.info(
                " Starting initial forecast asynchronously without waiting for AdaptiveLoadProfiles"
            )
            await asyncio.sleep(0)
            await sensor.async_update()
            _LOGGER.info(" Initial forecast completed")
        except Exception as err:
            _LOGGER.error("[OIG_CLOUD_ERROR][component=planner][corr=na][run=na] " + "Initial forecast failed: %s", err, exc_info=True)

    _create_background_task(sensor, _initial_refresh(), "oig_cloud_battery_forecast_initial_refresh")


def _create_background_task(sensor, coro, name: str):
    hass = getattr(sensor, "hass", None)
    if not hass:
        if hasattr(coro, "close"):
            coro.close()
        return None

    create_background = getattr(hass, "async_create_background_task", None)
    if callable(create_background):
        return create_background(coro, name=name)
    return hass.async_create_task(coro)


def _schedule_aggregations(sensor) -> None:
    async def _daily_aggregation_job(now):
        yesterday = (now.date() - timedelta(days=1)).strftime(DATE_FMT)
        _LOGGER.info(" Daily aggregation job triggered for %s", yesterday)
        await sensor._aggregate_daily(yesterday)

    async def _weekly_aggregation_job(now):
        if now.weekday() != 6:
            return
        year, week_num, _ = now.isocalendar()
        week_str = f"{year}-W{week_num:02d}"
        end_date = now.date().strftime(DATE_FMT)
        start_date = (now.date() - timedelta(days=6)).strftime(DATE_FMT)
        _LOGGER.info(" Weekly aggregation job triggered for %s", week_str)
        await sensor._aggregate_weekly(week_str, start_date, end_date)

    # M8: store the unsubs so the aggregation listeners are removed on teardown.
    sensor.async_on_remove(
        async_track_time_change(
            sensor.hass, _daily_aggregation_job, hour=0, minute=5, second=0
        )
    )
    _LOGGER.debug(" Scheduled daily aggregation at 00:05")

    sensor.async_on_remove(
        async_track_time_change(
            sensor.hass, _weekly_aggregation_job, hour=23, minute=55, second=0
        )
    )
    _LOGGER.debug(" Scheduled weekly aggregation at Sunday 23:55")
