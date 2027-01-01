"""Distributor/OIG reconciliation: which source wins per hour, and the deviation."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.oig_cloud.grid_metering.reconcile import (
    Deviation,
    build_flow_report,
    changed_days,
    compare,
    complete_days,
    effective_totals,
    local_day_bounds,
)

PRAGUE = ZoneInfo("Europe/Prague")


def _day_hours(day: date, value: float) -> dict[datetime, float]:
    start, end = local_day_bounds(day, PRAGUE)
    hours = {}
    hour = start
    while hour < end:
        hours[hour] = value
        hour += timedelta(hours=1)
    return hours


def test_distributor_hour_replaces_oig_and_other_hours_stay_oig():
    h0 = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    h1 = h0 + timedelta(hours=1)
    h2 = h0 + timedelta(hours=2)
    oig = {h0: 1.0, h1: 2.0, h2: 3.0}
    distributor = {h0: 1.2, h1: 1.8}  # h2 not delivered yet

    totals = effective_totals(oig, distributor, h0, h2 + timedelta(hours=1))

    assert totals.total_kwh == 6.0  # 1.2 + 1.8 + 3.0
    assert totals.distributor_kwh == 3.0
    assert totals.oig_kwh == 3.0
    assert (totals.distributor_hours, totals.oig_hours) == (2, 1)


def test_distributor_only_hour_counts_even_without_oig():
    h0 = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    totals = effective_totals({}, {h0: 0.7}, h0, h0 + timedelta(hours=1))
    assert totals.total_kwh == 0.7
    assert totals.distributor_hours == 1


def test_without_distributor_data_totals_are_pure_oig():
    h0 = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    oig = {h0: 1.5, h0 + timedelta(hours=1): 0.5}
    totals = effective_totals(oig, {}, h0, h0 + timedelta(hours=2))
    assert totals.total_kwh == 2.0
    assert totals.distributor_hours == 0


def test_deviation_compares_only_hours_both_sources_have():
    h0 = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    oig = {h0: 1.1, h0 + timedelta(hours=1): 5.0}
    distributor = {h0: 1.0, h0 + timedelta(hours=2): 9.0}

    deviation = compare(oig, distributor, h0, h0 + timedelta(hours=3))

    assert deviation.hours == 1
    assert deviation.oig_kwh == 1.1
    assert deviation.distributor_kwh == 1.0
    assert deviation.deviation_kwh == 0.1
    assert deviation.deviation_percent == 10.0


def test_deviation_is_negative_when_oig_measures_less():
    assert Deviation(oig_kwh=9.0, distributor_kwh=10.0, hours=24).deviation_percent == -10.0


def test_deviation_without_common_hours_or_tiny_base_has_no_value():
    assert Deviation(0.0, 0.0, 0).deviation_kwh is None
    assert Deviation(0.0, 0.0, 0).deviation_percent is None
    tiny = Deviation(oig_kwh=0.2, distributor_kwh=0.001, hours=3)
    assert tiny.deviation_kwh == 0.199
    assert tiny.deviation_percent is None


def test_complete_days_require_every_local_hour_including_dst_days():
    # 25 Oct 2026 has 25 hours in Prague (DST ends), 29 Mar 2026 has 23.
    autumn = _day_hours(date(2026, 10, 25), 1.0)
    spring = _day_hours(date(2026, 3, 29), 1.0)
    assert len(autumn) == 25
    assert len(spring) == 23
    partial = dict(list(_day_hours(date(2026, 10, 26), 1.0).items())[:20])

    days = complete_days({**autumn, **spring, **partial}, date(2026, 12, 1), PRAGUE, 10)

    assert days == [date(2026, 10, 25), date(2026, 3, 29)]


def test_complete_days_skip_today_and_respect_limit():
    hours = {}
    for offset in range(5):
        hours.update(_day_hours(date(2026, 12, 7) + timedelta(days=offset), 1.0))
    days = complete_days(hours, date(2026, 12, 11), PRAGUE, 2)
    assert days == [date(2026, 12, 10), date(2026, 12, 9)]


def test_changed_days_reports_new_changed_and_withdrawn_hours():
    d10 = _day_hours(date(2026, 12, 10), 1.0)
    d11 = _day_hours(date(2026, 12, 11), 1.0)
    previous = {**d10}
    current = {**d10, **d11}
    assert changed_days(previous, current, PRAGUE) == [date(2026, 12, 11)]

    corrected = dict(current)
    first = min(d10)
    corrected[first] = 1.5
    assert changed_days(current, corrected, PRAGUE) == [date(2026, 12, 10)]
    assert changed_days(current, d11, PRAGUE) == [date(2026, 12, 10)]
    assert changed_days(current, dict(current), PRAGUE) == []


def test_flow_report_month_previous_month_and_last_day():
    now = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)
    oig: dict[datetime, float] = {}
    distributor: dict[datetime, float] = {}
    for day in (date(2026, 11, 30), date(2026, 12, 10), date(2026, 12, 11)):
        oig.update(_day_hours(day, 1.05))
        distributor.update(_day_hours(day, 1.0))
    # Today's finished hours: the recorder has no row for the running hour.
    today = _day_hours(date(2026, 12, 12), 2.0)
    oig.update({h: v for h, v in today.items() if h + timedelta(hours=1) <= now})

    report = build_flow_report(oig, distributor, now, PRAGUE)

    assert report.last_day is not None
    assert report.last_day.day == date(2026, 12, 11)
    assert report.last_day.deviation.deviation_percent == 5.0
    assert [d.day for d in report.recent_days] == [
        date(2026, 12, 11),
        date(2026, 12, 10),
        date(2026, 11, 30),
    ]
    # December: two distributor days + today's ten finished OIG hours
    # (local midnight = 23:00 UTC, now 09:30 UTC).
    assert report.month.distributor_hours == 48
    assert report.month.oig_hours == 10
    assert report.month.total_kwh == 48.0 + 20.0
    assert report.month_deviation.hours == 48
    assert report.previous_month_deviation.hours == 24
    assert report.previous_month_deviation.deviation_kwh == 1.2
    assert report.last_distributor_hour == max(distributor)
