"""Grid metering end to end: without a distributor source, with late PND readings.

The recorder is replaced by a fake that serves hourly ``change`` series, the way
``read_hourly_energy`` returns them. A separate test runs the real recorder.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from homeassistant.util import dt as dt_util

from custom_components.oig_cloud import sensor as sensor_platform
from custom_components.oig_cloud.grid_metering.entities import (
    OigGridMeteringSensor,
    create_sensors,
    expected_sensor_types,
)
from custom_components.oig_cloud.grid_metering.ledger import EXPORT, IMPORT, CostDelta
from custom_components.oig_cloud.grid_metering.manager import (
    PERIOD_MONTH,
    PERIOD_TODAY,
    PERIOD_YEAR,
    STATUS_MISSING,
    STATUS_NOT_ENERGY,
    STATUS_OK,
    GridMeteringManager,
    configured_sources,
    oig_statistic_id,
)
from custom_components.oig_cloud.grid_metering.reconcile import local_day_bounds

BOX = "2206237016"
PND_IMPORT = "cez_pnd:859182400000000001_consumption"
PND_EXPORT = "cez_pnd:859182400000000001_production"
OIG_IMPORT = f"sensor.oig_{BOX}_ac_in_ac_ad"
OIG_EXPORT = f"sensor.oig_{BOX}_ac_in_ac_pd"
NOW = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)  # 10:30 in Prague
DEC_11 = date(2026, 12, 11)


class FakeStore:
    def __init__(self, data: Any = None) -> None:
        self.data = data
        self.saved: Any = None

    async def async_load(self) -> Any:
        return self.data

    async def async_save(self, data: Any) -> None:
        self.saved = data

    def async_delay_save(self, data_func, delay: float = 0) -> None:
        self.saved = data_func()


class FakeRecorder:
    """Serves ``{statistic_id: {hour: kWh}}`` like read_hourly_energy."""

    def __init__(self) -> None:
        self.series: Dict[str, Dict[datetime, float]] = {}
        self.status: Dict[str, str] = {}
        self.fail = False
        self.calls: List[tuple] = []

    async def __call__(self, ids, start, end):
        self.calls.append((list(ids), start, end))
        if self.fail:
            raise RuntimeError("recorder unavailable")
        status = {
            sid: self.status.get(sid, STATUS_OK if sid in self.series else STATUS_MISSING)
            for sid in ids
        }
        data = {
            sid: dict(self.series[sid])
            for sid in ids
            if status[sid] == STATUS_OK and sid in self.series
        }
        return data, status


def _hours(day: date) -> List[datetime]:
    start, end = local_day_bounds(day, dt_util.get_default_time_zone())
    out = []
    while start < end:
        out.append(start)
        start += timedelta(hours=1)
    return out


def _series(day: date, kwh: float) -> Dict[datetime, float]:
    return {hour: kwh for hour in _hours(day)}


def _finished_hours_today(kwh: float) -> Dict[datetime, float]:
    return {h: kwh for h in _hours(NOW.date()) if h + timedelta(hours=1) <= NOW}


def _book_oig_costs(manager: GridMeteringManager, day: date, kwh: float, price: float):
    """What the grid cost sensors integrate: one step per hour (all phases)."""
    for hour in _hours(day):
        manager.record_cost(
            hour + timedelta(minutes=30),
            CostDelta(
                import_kwh=kwh,
                import_cost=kwh * price,
                export_kwh=0.0,
                export_revenue=0.0,
                buy_price=price,
                sell_price=1.0,
                hours=1.0,
            ),
        )


@pytest.fixture
async def prague(hass):
    await hass.config.async_set_time_zone("Europe/Prague")
    return hass


async def _manager(hass, sources=None, recorder=None, store=None) -> GridMeteringManager:
    manager = GridMeteringManager(
        hass,
        BOX,
        sources if sources is not None else {IMPORT: PND_IMPORT},
        store=store or FakeStore(),
        fetch=recorder or FakeRecorder(),
    )
    await manager.async_load()
    return manager


# --- mode 1: no distributor source --------------------------------------------


def test_without_sources_nothing_is_configured():
    assert configured_sources({}) == {}
    assert configured_sources({"grid_meter_import_statistic": "  "}) == {}
    assert expected_sensor_types({}) == set()


def test_without_sources_the_platform_creates_no_manager_and_no_sensors(hass):
    entry = SimpleNamespace(options={"enable_pricing": True}, async_on_unload=lambda f: None)
    coordinator = SimpleNamespace()
    assert sensor_platform._setup_grid_metering(hass, entry, coordinator, BOX) is None
    assert not hasattr(coordinator, "grid_metering")
    assert sensor_platform._create_grid_metering_sensors(coordinator, None) == []


def test_sources_select_sensors_per_flow():
    only_import = expected_sensor_types({"grid_meter_import_statistic": PND_IMPORT})
    assert only_import == {
        "grid_metered_import_month",
        "grid_import_deviation_day",
        "grid_import_deviation_day_percent",
        "grid_import_deviation_month",
        "grid_import_deviation_month_percent",
    }
    both = expected_sensor_types(
        {"grid_meter_import_statistic": PND_IMPORT, "grid_meter_export_statistic": PND_EXPORT}
    )
    assert len(both) == 10


async def test_platform_starts_manager_when_source_is_configured(prague, monkeypatch):
    started: List[Any] = []
    monkeypatch.setattr(
        sensor_platform, "start_background", lambda hass, coro, name: started.append(coro)
    )
    unload: List[Any] = []
    entry = SimpleNamespace(
        options={"grid_meter_import_statistic": f" {PND_IMPORT} "},
        async_on_unload=unload.append,
    )
    coordinator = SimpleNamespace()

    manager = sensor_platform._setup_grid_metering(prague, entry, coordinator, BOX)

    assert coordinator.grid_metering is manager
    assert manager.sources == {IMPORT: PND_IMPORT}
    assert unload == [manager.async_stop]
    for coro in started:
        coro.close()
    sensors = sensor_platform._create_grid_metering_sensors(coordinator, manager)
    assert {s._sensor_type for s in sensors} == expected_sensor_types(entry.options)


# --- mode 2: distributor readings arrive late -----------------------------------


async def test_month_uses_oig_until_readings_arrive_then_recalculates(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = {**_series(DEC_11, 1.1), **_finished_hours_today(2.0)}
    manager = await _manager(prague, recorder=recorder)
    _book_oig_costs(manager, DEC_11, kwh=1.1, price=4.0)

    # 06:00 – cez_pnd has not imported anything yet: OIG everywhere.
    snapshot = await manager.async_refresh(NOW)
    view = snapshot.flows[IMPORT]
    assert view.status == STATUS_MISSING
    assert view.report.month.total_kwh == pytest.approx(24 * 1.1 + 10 * 2.0)
    assert view.report.month.distributor_hours == 0
    assert view.report.last_day is None
    assert manager.cost_correction(IMPORT, PERIOD_MONTH, NOW).hours == 0

    # Later the PND readings for 11 Dec land in the recorder.
    recorder.series[PND_IMPORT] = _series(DEC_11, 1.0)
    later = NOW + timedelta(hours=1)
    snapshot = await manager.async_refresh(later)
    view = snapshot.flows[IMPORT]
    assert view.status == STATUS_OK
    assert view.recalculated_days == (DEC_11,)
    assert view.recalculated_at == later
    month = view.report.month
    assert month.distributor_hours == 24
    assert month.distributor_kwh == pytest.approx(24.0)
    assert month.oig_hours == 10  # today stays on OIG
    assert month.total_kwh == pytest.approx(24.0 + 20.0)
    # Deviation 1.1 vs 1.0 kWh per hour = +10 %, for the day and the month.
    assert view.report.last_day.day == DEC_11
    assert view.report.last_day.deviation.deviation_kwh == pytest.approx(2.4)
    assert view.report.last_day.deviation.deviation_percent == pytest.approx(10.0)
    assert view.report.month_deviation.deviation_percent == pytest.approx(10.0)
    # Cost: 24 h × (1.0 − 1.1) kWh × 4 CZK = −9.6 CZK for the month and year.
    month_fix = manager.cost_correction(IMPORT, PERIOD_MONTH, later)
    assert month_fix.hours == 24
    assert month_fix.amount == pytest.approx(-9.6)
    assert manager.cost_correction(IMPORT, PERIOD_YEAR, later).amount == pytest.approx(-9.6)
    assert manager.cost_correction(IMPORT, PERIOD_TODAY, later).hours == 0
    # Export has no source: no correction at all.
    assert manager.cost_correction(EXPORT, PERIOD_MONTH, later) is None


async def test_revised_reading_recalculates_only_its_day(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = _series(DEC_11, 1.1)
    recorder.series[PND_IMPORT] = _series(DEC_11, 1.0)
    manager = await _manager(prague, recorder=recorder)
    _book_oig_costs(manager, DEC_11, kwh=1.1, price=4.0)
    first = await manager.async_refresh(NOW)
    assert first.flows[IMPORT].recalculated_days == ()  # baseline after start

    revised = dict(recorder.series[PND_IMPORT])
    first_hour = min(revised)
    revised[first_hour] = 3.0
    recorder.series[PND_IMPORT] = revised
    snapshot = await manager.async_refresh(NOW + timedelta(hours=1))

    assert snapshot.flows[IMPORT].recalculated_days == (DEC_11,)
    assert snapshot.flows[IMPORT].report.month.distributor_kwh == pytest.approx(26.0)
    fix = manager.cost_correction(IMPORT, PERIOD_MONTH, NOW + timedelta(hours=1))
    assert fix.amount == pytest.approx(-9.6 + 2.0 * 4.0)

    unchanged = await manager.async_refresh(NOW + timedelta(hours=2))
    # Nothing new: the last recalculation stays visible, with its time.
    assert unchanged.flows[IMPORT].recalculated_days == (DEC_11,)
    assert unchanged.flows[IMPORT].recalculated_at == NOW + timedelta(hours=1)


async def test_refresh_reads_this_and_previous_month(prague):
    recorder = FakeRecorder()
    manager = await _manager(
        prague, sources={IMPORT: PND_IMPORT, EXPORT: PND_EXPORT}, recorder=recorder
    )
    await manager.async_refresh(NOW)
    ids, start, end = recorder.calls[-1]
    assert set(ids) == {PND_IMPORT, PND_EXPORT, OIG_IMPORT, OIG_EXPORT}
    assert start == datetime(2026, 10, 31, 23, tzinfo=timezone.utc)  # 1 Nov local
    assert end == NOW


async def test_wrong_unit_keeps_ledger_and_last_readings(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = _series(DEC_11, 1.1)
    recorder.series[PND_IMPORT] = _series(DEC_11, 1.0)
    manager = await _manager(prague, recorder=recorder)
    _book_oig_costs(manager, DEC_11, kwh=1.1, price=4.0)
    await manager.async_refresh(NOW)

    recorder.status[PND_IMPORT] = STATUS_NOT_ENERGY
    snapshot = await manager.async_refresh(NOW + timedelta(hours=1))

    assert snapshot.flows[IMPORT].status == STATUS_NOT_ENERGY
    assert snapshot.flows[IMPORT].report.month.distributor_hours == 24
    assert manager.cost_correction(IMPORT, PERIOD_MONTH, NOW).hours == 24


async def test_failed_read_keeps_previous_snapshot(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = _series(DEC_11, 1.1)
    manager = await _manager(prague, recorder=recorder)
    first = await manager.async_refresh(NOW)
    recorder.fail = True
    assert await manager.async_refresh(NOW + timedelta(hours=1)) is first
    assert manager.snapshot is first


async def test_steps_booked_before_the_ledger_loads_are_kept(prague):
    hour = datetime(2026, 12, 11, 8, tzinfo=timezone.utc)
    saved = await _manager(prague)
    _book_oig_costs(saved, DEC_11, kwh=1.0, price=3.0)
    store = FakeStore(saved.ledger.to_dict())

    manager = GridMeteringManager(prague, BOX, {IMPORT: PND_IMPORT}, store=store, fetch=FakeRecorder())
    manager.record_cost(
        hour + timedelta(minutes=10),
        CostDelta(0.5, 1.5, 0.0, 0.0, 3.0, 1.0, 0.1),
    )
    assert manager.cost_correction(IMPORT, PERIOD_MONTH, NOW) is None  # not loaded
    await manager.async_load()

    assert manager.ledger.hour(hour).import_kwh == pytest.approx(1.5)
    assert len(manager.ledger) == 24


async def test_start_schedules_refreshes_and_stop_saves(prague):
    store = FakeStore()
    manager = GridMeteringManager(prague, BOX, {IMPORT: PND_IMPORT}, store=store, fetch=FakeRecorder())
    await manager.async_start()
    assert len(manager._unsubs) == 3  # hourly, after start, cez_pnd event
    _book_oig_costs(manager, DEC_11, kwh=1.0, price=3.0)

    await manager.async_stop()

    assert manager._unsubs == []
    assert len(store.saved["hours"]) == 24


async def test_start_after_stop_does_not_schedule(prague):
    manager = GridMeteringManager(prague, BOX, {IMPORT: PND_IMPORT}, store=FakeStore(), fetch=FakeRecorder())
    await manager.async_stop()
    await manager.async_start()
    assert manager._unsubs == []


# --- sensors -----------------------------------------------------------------


def _coordinator() -> Any:
    return SimpleNamespace(
        forced_box_id=BOX,
        data={BOX: {}},
        last_update_success=True,
        async_add_listener=lambda *a, **k: (lambda: None),
    )


def _sensors(manager) -> Dict[str, OigGridMeteringSensor]:
    return {s._sensor_type: s for s in create_sensors(_coordinator(), manager)}


async def test_sensors_show_reconciled_month_and_deviations(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = {**_series(DEC_11, 1.1), **_finished_hours_today(2.0)}
    recorder.series[PND_IMPORT] = _series(DEC_11, 1.0)
    recorder.series[OIG_EXPORT] = _series(DEC_11, 0.45)
    recorder.series[PND_EXPORT] = _series(DEC_11, 0.5)
    manager = await _manager(
        prague, sources={IMPORT: PND_IMPORT, EXPORT: PND_EXPORT}, recorder=recorder
    )
    sensors = _sensors(manager)
    assert len(sensors) == 10
    assert not sensors["grid_metered_import_month"].available
    assert sensors["grid_metered_import_month"].native_value is None

    updates: List[str] = []
    for sensor in sensors.values():
        manager.async_add_listener(lambda s=sensor: updates.append(s._sensor_type))
    await manager.async_refresh(NOW)
    assert len(updates) == 10

    month = sensors["grid_metered_import_month"]
    assert month.available
    assert month.native_value == pytest.approx(44.0)
    attrs = month.extra_state_attributes
    assert attrs["distributor_hours"] == 24
    assert attrs["oig_hours"] == 10
    assert attrs["source_statistic"] == PND_IMPORT
    assert attrs["oig_statistic"] == OIG_IMPORT
    assert attrs["source_status"] == STATUS_OK
    assert month.last_reset == datetime(2026, 12, 1, tzinfo=dt_util.get_default_time_zone())

    assert sensors["grid_import_deviation_day"].native_value == pytest.approx(2.4)
    assert sensors["grid_import_deviation_day_percent"].native_value == pytest.approx(10.0)
    day_attrs = sensors["grid_import_deviation_day"].extra_state_attributes
    assert day_attrs["date"] == "2026-12-11"
    assert day_attrs["recent_days"][0]["deviation_percent"] == pytest.approx(10.0)
    assert sensors["grid_import_deviation_month_percent"].native_value == pytest.approx(10.0)
    month_attrs = sensors["grid_import_deviation_month"].extra_state_attributes
    assert month_attrs["hours_compared"] == 24
    assert month_attrs["previous_month_hours_compared"] == 0
    assert month_attrs["previous_month_deviation_kwh"] is None

    # Export: OIG measured 0.45 against the meter's 0.5 per hour = −10 %.
    assert sensors["grid_export_deviation_day_percent"].native_value == pytest.approx(-10.0)
    assert sensors["grid_export_deviation_month"].native_value == pytest.approx(-1.2)
    assert sensors["grid_metered_export_month"].native_value == pytest.approx(12.0)
    assert sensors["grid_metered_export_month"].last_reset is not None
    assert sensors["grid_export_deviation_day"].last_reset is None


async def test_deviation_sensors_are_empty_until_a_full_day_is_measured(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = _series(DEC_11, 1.1)
    recorder.series[PND_IMPORT] = dict(list(_series(DEC_11, 1.0).items())[:5])
    manager = await _manager(prague, recorder=recorder)
    sensors = _sensors(manager)
    await manager.async_refresh(NOW)

    assert sensors["grid_import_deviation_day"].native_value is None
    assert sensors["grid_import_deviation_day"].extra_state_attributes["date"] is None
    # The month compares the five hours the meter already delivered.
    assert sensors["grid_import_deviation_month"].native_value == pytest.approx(0.5)


async def test_sensor_listener_is_removed_with_the_entity(prague):
    manager = await _manager(prague)
    sensor = _sensors(manager)["grid_metered_import_month"]
    sensor.hass = prague
    sensor.async_write_ha_state = lambda: None
    await sensor.async_added_to_hass()
    assert len(manager._listeners) == 1
    await sensor.async_will_remove_from_hass()
    assert manager._listeners == []


def test_oig_statistic_ids_are_the_box_grid_counters():
    assert oig_statistic_id(BOX, IMPORT) == OIG_IMPORT
    assert oig_statistic_id(BOX, EXPORT) == OIG_EXPORT


def test_entity_cleanup_keeps_metering_sensors_only_for_configured_flows():
    from custom_components.oig_cloud.sensors.SENSOR_TYPES_GRID_METERING import (
        SENSOR_TYPES_GRID_METERING,
    )

    metering = set(SENSOR_TYPES_GRID_METERING)
    hass = SimpleNamespace(data={"oig_cloud": {"entry": {}}})
    entry = SimpleNamespace(entry_id="entry", options={"enable_pricing": True})
    assert not sensor_platform._get_expected_sensor_types(hass, entry) & metering

    entry.options = {"grid_meter_export_statistic": PND_EXPORT}
    kept = sensor_platform._get_expected_sensor_types(hass, entry) & metering
    assert kept == {t for t in metering if t.startswith("grid_export") or t == "grid_metered_export_month"}


async def test_refresh_saves_the_ledger_but_single_steps_do_not(prague):
    store = FakeStore()
    recorder = FakeRecorder()
    recorder.series[PND_IMPORT] = _series(DEC_11, 1.0)
    manager = await _manager(prague, recorder=recorder, store=store)
    _book_oig_costs(manager, DEC_11, kwh=1.1, price=4.0)
    assert store.saved is None

    await manager.async_refresh(NOW)

    hours = store.saved["hours"]
    assert len(hours) == 24
    assert all(values[7] == 1.0 for values in hours.values())  # distributor kWh kept
