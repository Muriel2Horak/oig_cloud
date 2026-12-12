"""Grid cost ledger: OIG money per hour and its re-pricing by distributor readings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.oig_cloud.grid_metering.ledger import (
    EXPORT,
    IMPORT,
    CostDelta,
    GridCostLedger,
    HourCost,
)

PRAGUE = ZoneInfo("Europe/Prague")
H = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)


def _step(
    import_kwh=0.0, buy=4.0, export_kwh=0.0, sell=1.0, hours=0.25
) -> CostDelta:
    return CostDelta(
        import_kwh=import_kwh,
        import_cost=import_kwh * buy,
        export_kwh=export_kwh,
        export_revenue=export_kwh * sell,
        buy_price=buy,
        sell_price=sell,
        hours=hours,
    )


def test_steps_are_booked_into_their_utc_hour():
    ledger = GridCostLedger()
    ledger.record(H + timedelta(minutes=5), _step(import_kwh=1.0))
    ledger.record(H + timedelta(minutes=50), _step(import_kwh=0.5))
    ledger.record(H + timedelta(minutes=65), _step(import_kwh=2.0))

    assert len(ledger) == 2
    assert ledger.hour(H).import_kwh == pytest.approx(1.5)
    assert ledger.hour(H).import_cost == pytest.approx(6.0)
    assert ledger.hour(H + timedelta(hours=1)).import_kwh == pytest.approx(2.0)


def test_distributor_hour_is_priced_by_the_oig_energy_weighted_price():
    """Cheap quarter with most energy pulls the hour's price down."""
    ledger = GridCostLedger()
    ledger.record(H, _step(import_kwh=3.0, buy=2.0))  # cheap quarter, big draw
    ledger.record(H + timedelta(minutes=15), _step(import_kwh=1.0, buy=6.0))
    record = ledger.hour(H)
    assert record.unit_price(IMPORT) == pytest.approx(3.0)  # (6 + 6) / 4 kWh

    ledger.apply_distributor(IMPORT, {H: 5.0}, H, H + timedelta(hours=1))

    # distributor 5 kWh × 3 CZK = 15; OIG booked 12 → correction +3
    assert record.correction(IMPORT) == pytest.approx(3.0)
    correction = ledger.correction(IMPORT, H, H + timedelta(hours=1), PRAGUE)
    assert correction.amount == pytest.approx(3.0)
    assert correction.hours == 1


def test_hour_without_oig_energy_uses_time_weighted_price():
    ledger = GridCostLedger()
    ledger.record(H, _step(import_kwh=0.0, buy=2.0, hours=0.5))
    ledger.record(H + timedelta(minutes=30), _step(import_kwh=0.0, buy=4.0, hours=0.5))
    ledger.apply_distributor(IMPORT, {H: 1.0}, H, H + timedelta(hours=1))
    assert ledger.hour(H).correction(IMPORT) == pytest.approx(3.0)


def test_hour_without_any_price_gets_no_correction():
    record = HourCost(distributor_import_kwh=2.0)
    assert record.unit_price(IMPORT) is None
    assert record.correction(IMPORT) is None


def test_export_is_repriced_with_sell_price():
    ledger = GridCostLedger()
    ledger.record(H, _step(export_kwh=4.0, sell=1.5))
    ledger.apply_distributor(EXPORT, {H: 3.0}, H, H + timedelta(hours=1))
    correction = ledger.correction(EXPORT, H, H + timedelta(hours=1), PRAGUE)
    assert correction.amount == pytest.approx(-1.5)  # 3 × 1.5 − 6


def test_hours_without_distributor_reading_keep_oig_money():
    ledger = GridCostLedger()
    ledger.record(H, _step(import_kwh=1.0))
    ledger.record(H + timedelta(hours=1), _step(import_kwh=1.0))
    ledger.apply_distributor(IMPORT, {H: 2.0}, H, H + timedelta(hours=2))
    correction = ledger.correction(IMPORT, H, H + timedelta(hours=2), PRAGUE)
    assert correction.hours == 1
    assert correction.amount == pytest.approx(4.0)


def test_withdrawn_reading_withdraws_its_correction():
    ledger = GridCostLedger()
    ledger.record(H, _step(import_kwh=1.0))
    assert ledger.apply_distributor(IMPORT, {H: 2.0}, H, H + timedelta(hours=1)) == 1
    assert ledger.apply_distributor(IMPORT, {}, H, H + timedelta(hours=1)) == 1
    assert ledger.correction(IMPORT, H, H + timedelta(hours=1), PRAGUE).hours == 0


def test_apply_distributor_leaves_hours_outside_the_window_alone():
    ledger = GridCostLedger()
    ledger.record(H, _step(import_kwh=1.0))
    ledger.apply_distributor(IMPORT, {H: 2.0}, H, H + timedelta(hours=1))
    ledger.apply_distributor(IMPORT, {}, H + timedelta(hours=1), H + timedelta(hours=5))
    assert ledger.hour(H).distributor_import_kwh == 2.0


def test_compaction_keeps_corrections_per_local_day():
    ledger = GridCostLedger()
    old = datetime(2026, 10, 5, 10, tzinfo=timezone.utc)
    ledger.record(old, _step(import_kwh=1.0, buy=4.0))
    ledger.apply_distributor(IMPORT, {old: 1.5}, old, old + timedelta(hours=1))
    ledger.record(H, _step(import_kwh=1.0))

    folded = ledger.compact(datetime(2026, 11, 1, tzinfo=timezone.utc), PRAGUE)

    assert folded == 1
    assert ledger.hour(old) is None
    year_start = datetime(2025, 12, 31, 23, tzinfo=timezone.utc)
    correction = ledger.correction(IMPORT, year_start, H + timedelta(hours=1), PRAGUE)
    assert correction.amount == pytest.approx(2.0)  # 0.5 kWh × 4 CZK, kept for the year
    october = ledger.correction(
        IMPORT,
        datetime(2026, 9, 30, 22, tzinfo=timezone.utc),
        datetime(2026, 10, 31, 23, tzinfo=timezone.utc),
        PRAGUE,
    )
    assert october.amount == pytest.approx(2.0)


def test_compaction_drops_day_corrections_past_retention():
    ledger = GridCostLedger()
    ancient = datetime(2025, 1, 5, 10, tzinfo=timezone.utc)
    ledger.record(ancient, _step(import_kwh=1.0))
    ledger.apply_distributor(IMPORT, {ancient: 2.0}, ancient, ancient + timedelta(hours=1))
    ledger.compact(datetime(2026, 12, 1, tzinfo=timezone.utc), PRAGUE)
    assert ledger.to_dict()["days"] == {}


def test_round_trip_through_storage_payload():
    ledger = GridCostLedger()
    ledger.record(H, _step(import_kwh=1.25, export_kwh=0.5))
    ledger.apply_distributor(IMPORT, {H: 1.5}, H, H + timedelta(hours=1))
    old = datetime(2026, 10, 5, 10, tzinfo=timezone.utc)
    ledger.record(old, _step(import_kwh=1.0))
    ledger.apply_distributor(IMPORT, {old: 2.0}, old, old + timedelta(hours=1))
    ledger.compact(datetime(2026, 11, 1, tzinfo=timezone.utc), PRAGUE)

    restored = GridCostLedger.from_dict(ledger.to_dict())

    assert restored.to_dict() == ledger.to_dict()
    assert restored.hour(H).distributor_import_kwh == 1.5
    assert restored.hour(H).distributor_export_kwh is None


@pytest.mark.parametrize(
    "payload",
    [None, [], {"version": 99}, {"version": 1, "hours": {"bad": [1]}, "days": {"x": []}}],
)
def test_unreadable_payload_starts_empty(payload):
    ledger = GridCostLedger.from_dict(payload)
    assert len(ledger) == 0
    assert ledger.to_dict()["days"] == {}
