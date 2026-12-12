"""read_hourly_energy against Home Assistant's real recorder.

Imports statistics the way the cez_pnd integration does (external
``cez_pnd:<EAN>_consumption``, kWh, hourly state + cumulative sum) and the way
the recorder compiles the box counter (``sensor.oig_<box>_ac_in_ac_ad``, Wh),
then checks the hourly kWh, the unit conversion and the per-ID status.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_import_statistics,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.oig_cloud.grid_metering.ledger import IMPORT
from custom_components.oig_cloud.grid_metering.manager import (
    STATUS_MISSING,
    STATUS_NOT_ENERGY,
    STATUS_OK,
    GridMeteringManager,
    read_hourly_energy,
)

BOX = "2206237016"
PND = "cez_pnd:859182400000000001_consumption"
OIG = f"sensor.oig_{BOX}_ac_in_ac_ad"
PRICE = "cez_pnd:859182400000000001_cost_total"
START = datetime(2026, 12, 10, 23, tzinfo=timezone.utc)  # 11 Dec 00:00 Prague


def _rows(values, start=START):
    rows, total = [], 0.0
    for index, value in enumerate(values):
        total += value
        rows.append({"start": start + timedelta(hours=index), "state": value, "sum": total})
    return rows


def _meta(statistic_id, source, unit, unit_class):
    return {
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "name": statistic_id,
        "source": source,
        "statistic_id": statistic_id,
        "unit_class": unit_class,
        "unit_of_measurement": unit,
    }


async def _seed(hass):
    async_add_external_statistics(hass, _meta(PND, "cez_pnd", "kWh", "energy"), _rows([1.0, 1.5, 0.25]))
    async_import_statistics(hass, _meta(OIG, "recorder", "Wh", "energy"), _rows([1100.0, 1400.0, 300.0, 900.0]))
    async_add_external_statistics(hass, _meta(PRICE, "cez_pnd", "CZK", None), _rows([5.0, 6.0]))
    await async_wait_recording_done(hass)


async def test_hourly_kwh_and_status_from_the_real_recorder(recorder_mock_compat, hass):
    await _seed(hass)
    from homeassistant.helpers.recorder import get_instance

    series, status = await get_instance(hass).async_add_executor_job(
        read_hourly_energy,
        hass,
        [PND, OIG, PRICE, "cez_pnd:000000000000000000_consumption"],
        START,
        START + timedelta(hours=6),
    )

    assert status == {
        PND: STATUS_OK,
        OIG: STATUS_OK,
        PRICE: STATUS_NOT_ENERGY,
        "cez_pnd:000000000000000000_consumption": STATUS_MISSING,
    }
    assert [series[PND][START + timedelta(hours=i)] for i in range(3)] == [1.0, 1.5, 0.25]
    # Wh statistics come back in kWh.
    assert series[OIG][START] == pytest.approx(1.1)
    assert series[OIG][START + timedelta(hours=3)] == pytest.approx(0.9)
    assert len(series[OIG]) == 4
    assert PRICE not in series


async def test_change_of_first_hour_in_window_uses_the_previous_sum(recorder_mock_compat, hass):
    await _seed(hass)
    from homeassistant.helpers.recorder import get_instance

    series, _ = await get_instance(hass).async_add_executor_job(
        read_hourly_energy, hass, [PND], START + timedelta(hours=1), START + timedelta(hours=6)
    )
    assert series[PND] == {
        START + timedelta(hours=1): 1.5,
        START + timedelta(hours=2): 0.25,
    }


async def test_manager_refresh_through_the_recorder(recorder_mock_compat, hass, freezer):
    await hass.config.async_set_time_zone("Europe/Prague")
    await _seed(hass)
    now = START + timedelta(hours=5)
    freezer.move_to(now)
    manager = GridMeteringManager(hass, BOX, {IMPORT: PND})
    await manager.async_load()

    snapshot = await manager.async_refresh(now)

    report = snapshot.flows[IMPORT].report
    assert snapshot.flows[IMPORT].status == STATUS_OK
    assert report.month.distributor_hours == 3
    assert report.month.oig_hours == 1
    assert report.month.total_kwh == pytest.approx(1.0 + 1.5 + 0.25 + 0.9)
    assert report.month_deviation.hours == 3
    assert report.month_deviation.deviation_kwh == pytest.approx(1.1 + 1.4 + 0.3 - 2.75)
