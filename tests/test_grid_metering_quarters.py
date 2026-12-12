"""Quarter-hour readings from cez_pnd (fork 1.1.11-mh.1, ``get_intervals``)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest
from homeassistant.core import SupportsResponse
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.oig_cloud.grid_metering import cez_pnd
from custom_components.oig_cloud.grid_metering.ledger import (
    EXPORT,
    IMPORT,
    CostDelta,
    GridCostLedger,
)
from custom_components.oig_cloud.grid_metering.manager import (
    EVENT_REFRESH_DELAY_SECONDS,
    PERIOD_MONTH,
    GridMeteringManager,
)
from tests.test_grid_metering_manager import (  # noqa: F401 (prague is a fixture)
    BOX,
    DEC_11,
    NOW,
    OIG_IMPORT,
    PND_EXPORT,
    PND_IMPORT,
    FakeRecorder,
    FakeStore,
    _hours,
    _series,
    prague,
)

EAN = "859182400000000001"
H = datetime(2026, 12, 11, 8, tzinfo=timezone.utc)


def _interval(start: datetime, consumption: Any, production: Any = None) -> Dict[str, Any]:
    return {
        "start_utc": start.isoformat(),
        "start_local": start.isoformat(),
        "consumption_kwh": consumption,
        "consumption_kw": None if consumption is None else consumption * 4,
        "production_kwh": production,
        "production_kw": None if production is None else production * 4,
    }


def _step(price: float, kwh: float = 1.0) -> CostDelta:
    return CostDelta(kwh, kwh * price, 0.0, 0.0, price, 1.0, 0.25)


# --- statistic IDs and the service response ------------------------------------


def test_ean_comes_from_the_matching_cez_pnd_statistic():
    assert cez_pnd.ean_for(PND_IMPORT, IMPORT) == EAN
    assert cez_pnd.ean_for(PND_EXPORT, EXPORT) == EAN
    assert cez_pnd.ean_for(PND_IMPORT, EXPORT) is None
    assert cez_pnd.ean_for("cez_pnd:859182400000000001_cost_total", IMPORT) is None
    assert cez_pnd.ean_for("sensor.elektromer_odber", IMPORT) is None


def test_only_hours_with_four_readings_are_taken():
    q = timedelta(minutes=15)
    response = {
        "intervals": [
            _interval(H, 0.1, 0.0),
            _interval(H + q, 0.2, 0.0),
            _interval(H + 2 * q, -0.01, 0.0),  # noise below zero counts as 0
            _interval(H + 3 * q, 0.4, 0.0),
            # next hour: one quarter unknown
            _interval(H + 4 * q, 0.5),
            _interval(H + 5 * q, None),
            _interval(H + 6 * q, 0.5),
            _interval(H + 7 * q, 0.5),
            {"start_utc": "not a time", "consumption_kwh": 9.0},
            {"start_utc": "2026-12-11T10:07:00+00:00", "consumption_kwh": 9.0},
            {"start_utc": "2026-12-11T10:00:00", "consumption_kwh": 9.0},
        ]
    }

    parsed = cez_pnd.parse_intervals(response)

    assert parsed[IMPORT] == {H: [0.1, 0.2, 0.0, 0.4]}
    assert parsed[EXPORT] == {H: [0.0, 0.0, 0.0, 0.0]}
    assert cez_pnd.parse_intervals({}) == {IMPORT: {}, EXPORT: {}}


def test_site_without_generation_has_no_export_quarters():
    q = timedelta(minutes=15)
    response = {"has_production": False, "intervals": [_interval(H + i * q, 0.1) for i in range(4)]}
    assert cez_pnd.parse_intervals(response)[EXPORT] == {}


async def test_service_is_read_from_the_store_only(hass):
    assert await cez_pnd.async_read_quarters(hass, EAN, DEC_11, DEC_11) == {}

    calls: List[Dict[str, Any]] = []

    async def _get_intervals(call):
        calls.append(dict(call.data))
        return {"intervals": [_interval(H + timedelta(minutes=15 * i), 0.25) for i in range(4)]}

    hass.services.async_register(
        "cez_pnd", "get_intervals", _get_intervals, supports_response=SupportsResponse.ONLY
    )
    quarters = await cez_pnd.async_read_quarters(hass, EAN, date(2026, 11, 1), DEC_11)

    assert calls == [
        {"ean": EAN, "start_date": "2026-11-01", "end_date": "2026-12-11", "fetch": False}
    ]
    assert quarters[IMPORT] == {H: [0.25, 0.25, 0.25, 0.25]}


# --- ledger: pricing per quarter ------------------------------------------------


def test_quarter_readings_are_priced_with_their_own_quarter_price():
    ledger = GridCostLedger()
    for index, price in enumerate((2.0, 4.0, 6.0, 8.0)):
        ledger.record(H + timedelta(minutes=15 * index + 5), _step(price))
    record = ledger.hour(H)
    assert record.import_cost == pytest.approx(20.0)  # OIG: 1 kWh in each quarter

    # The meter saw all 2 kWh in the cheapest quarter.
    ledger.apply_distributor(IMPORT, {H: 2.0}, H, H + timedelta(hours=1), {H: [2.0, 0, 0, 0]})
    assert record.correction(IMPORT) == pytest.approx(2.0 * 2.0 - 20.0)

    # Hourly only, the same 2 kWh are split like OIG's profile (5 CZK average).
    ledger.apply_distributor(IMPORT, {H: 2.0}, H, H + timedelta(hours=1))
    assert record.correction(IMPORT) == pytest.approx(2.0 * 5.0 - 20.0)


def test_zero_price_quarter_stays_zero_and_unseen_quarter_uses_hour_price():
    ledger = GridCostLedger()
    ledger.record(H + timedelta(minutes=1), _step(0.0, kwh=0.0))
    ledger.record(H + timedelta(minutes=16), _step(4.0))
    ledger.apply_distributor(
        IMPORT, {H: 3.0}, H, H + timedelta(hours=1), {H: [1.0, 1.0, 1.0, 0.0]}
    )
    # q0 at 0 CZK, q1 at 4 CZK, q2 not seen by OIG → hour price 4 CZK/kWh.
    assert ledger.hour(H).correction(IMPORT) == pytest.approx(0.0 + 4.0 + 4.0 - 4.0)


def test_quarter_readings_survive_storage():
    ledger = GridCostLedger()
    ledger.record(H + timedelta(minutes=40), _step(3.0))
    ledger.apply_distributor(IMPORT, {H: 1.0}, H, H + timedelta(hours=1), {H: [0.1, 0.2, 0.3, 0.4]})
    restored = GridCostLedger.from_dict(ledger.to_dict())
    record = restored.hour(H)
    assert record.distributor_import_quarters == [0.1, 0.2, 0.3, 0.4]
    assert record.quarter_hours == [0.0, 0.0, 0.25, 0.0]
    assert record.correction(IMPORT) == pytest.approx(ledger.hour(H).correction(IMPORT))


def test_ledger_saved_before_quarters_existed_still_loads():
    old_row = [1.0, 4.0, 0.0, 0.0, 1.0, 0.25, 0.25, 1.5, None]
    ledger = GridCostLedger.from_dict({"version": 1, "hours": {H.isoformat(): old_row}, "days": {}})
    record = ledger.hour(H)
    assert record.quarter_hours == [0.0, 0.0, 0.0, 0.0]
    assert record.correction(IMPORT) == pytest.approx(1.5 * 4.0 - 4.0)


# --- manager --------------------------------------------------------------------


class FakeQuarters:
    def __init__(self, data=None, fail=False) -> None:
        self.data = data or {}
        self.fail = fail
        self.calls: List[tuple] = []

    async def __call__(self, ean, first, last):
        self.calls.append((ean, first, last))
        if self.fail:
            raise RuntimeError("cez_pnd busy")
        return self.data


def _quarters(day: date, per_quarter: float) -> Dict[datetime, List[float]]:
    return {hour: [per_quarter] * 4 for hour in _hours(day)}


async def _manager(hass, recorder, quarters, sources=None) -> GridMeteringManager:
    manager = GridMeteringManager(
        hass,
        BOX,
        sources or {IMPORT: PND_IMPORT},
        store=FakeStore(),
        fetch=recorder,
        quarter_fetch=quarters,
    )
    await manager.async_load()
    return manager


async def test_quarters_fill_an_hour_missing_in_the_hourly_statistic(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = _series(DEC_11, 1.1)
    hourly = _series(DEC_11, 1.0)
    gap = sorted(hourly)[5]
    del hourly[gap]
    recorder.series[PND_IMPORT] = hourly
    quarters = FakeQuarters({IMPORT: _quarters(DEC_11, 0.25)})
    manager = await _manager(prague, recorder, quarters)

    snapshot = await manager.async_refresh(NOW)

    assert quarters.calls == [(EAN, date(2026, 11, 1), DEC_11)]
    view = snapshot.flows[IMPORT]
    assert view.quarter_hours == 24
    assert view.report.month.distributor_hours == 24
    assert view.report.last_day.day == DEC_11


async def test_measured_hours_are_repriced_per_quarter(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = {H: 4.0}
    recorder.series[PND_IMPORT] = {H: 4.0}
    quarters = FakeQuarters({IMPORT: {H: [4.0, 0.0, 0.0, 0.0]}})
    manager = await _manager(prague, recorder, quarters)
    for index, price in enumerate((1.0, 3.0, 3.0, 3.0)):
        manager.record_cost(H + timedelta(minutes=15 * index + 5), _step(price))

    await manager.async_refresh(NOW)

    # OIG: 1 kWh per quarter = 10 CZK; meter: 4 kWh in the 1 CZK quarter = 4 CZK.
    fix = manager.cost_correction(IMPORT, PERIOD_MONTH, NOW)
    assert fix.hours == 1
    assert fix.amount == pytest.approx(-6.0)


async def test_failed_quarter_read_falls_back_to_hourly(prague):
    recorder = FakeRecorder()
    recorder.series[OIG_IMPORT] = _series(DEC_11, 1.1)
    recorder.series[PND_IMPORT] = _series(DEC_11, 1.0)
    manager = await _manager(prague, recorder, FakeQuarters(fail=True))
    snapshot = await manager.async_refresh(NOW)
    assert snapshot.flows[IMPORT].quarter_hours == 0
    assert snapshot.flows[IMPORT].report.month.distributor_hours == 24


async def test_other_distributors_are_not_asked_for_quarters(prague):
    quarters = FakeQuarters()
    manager = await _manager(
        prague, FakeRecorder(), quarters, sources={IMPORT: "sensor.elektromer_odber"}
    )
    await manager.async_refresh(NOW)
    assert quarters.calls == []


async def test_new_cez_pnd_readings_trigger_a_refresh(prague, freezer):
    freezer.move_to(datetime(2026, 12, 12, 9, 0, 5, tzinfo=timezone.utc))
    recorder = FakeRecorder()
    manager = GridMeteringManager(
        prague, BOX, {IMPORT: PND_IMPORT}, store=FakeStore(), fetch=recorder,
        quarter_fetch=FakeQuarters(),
    )
    await manager.async_start()

    prague.bus.async_fire(cez_pnd.EVENT_INTERVALS_UPDATED, {"ean": "999", "status": "OK"})
    prague.bus.async_fire(cez_pnd.EVENT_INTERVALS_UPDATED, {"ean": EAN, "status": "OK"})
    prague.bus.async_fire(cez_pnd.EVENT_INTERVALS_UPDATED, {"ean": EAN, "status": "OK"})
    await prague.async_block_till_done()
    assert recorder.calls == []

    later = datetime(2026, 12, 12, 9, 0, 5, tzinfo=timezone.utc) + timedelta(
        seconds=EVENT_REFRESH_DELAY_SECONDS + 1
    )
    freezer.move_to(later)
    async_fire_time_changed(prague, later)
    await prague.async_block_till_done()

    assert len(recorder.calls) == 1  # two events, one refresh
    await manager.async_stop()
