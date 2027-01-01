"""Distributor meter readings for the OIG grid figures (Home Assistant side).

Reads hourly energy from the recorder's long-term statistics: the distributor
statistic the user configured (for ČEZ Distribuce PND via the cez_pnd
integration ``cez_pnd:<EAN>_consumption`` / ``cez_pnd:<EAN>_production``, or any
energy entity with statistics) and the box's own grid counters
(``sensor.oig_<box>_ac_in_ac_ad`` / ``_ac_in_ac_pd``). The readings come hours
or days late, so every refresh re-reads this and the previous month: hours the
distributor delivered since the last refresh replace the OIG values, and the
grid cost ledger re-prices them.

For cez_pnd sources the stored quarter-hours are read too (cez_pnd.py): fully
measured hours are then priced per quarter, and the refresh also runs shortly
after cez_pnd announces new readings.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import CONF_GRID_METER_EXPORT_STATISTIC, CONF_GRID_METER_IMPORT_STATISTIC
from . import cez_pnd
from .ledger import EXPORT, IMPORT, CostDelta, Correction, GridCostLedger
from .reconcile import (
    HOUR,
    FlowReport,
    build_flow_report,
    changed_days,
    floor_hour,
    local_midnight_utc,
    month_start,
    previous_month_start,
    with_quarter_sums,
)

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
STORE_KEY = "oig_cloud.grid_metering_{box_id}"
SAVE_DELAY_SECONDS = 120
# The recorder compiles the previous hour's statistics a few minutes past the
# hour; refreshing at :20 picks them up together with any new distributor data.
REFRESH_MINUTE = 20
STARTUP_REFRESH_DELAY_SECONDS = 120
# After cez_pnd announces new readings, give the recorder time to commit the
# hourly statistics it imported in the same run.
EVENT_REFRESH_DELAY_SECONDS = 60
# Integration steps kept while the saved ledger loads (a few minutes of ticks).
_MAX_PENDING_STEPS = 1000

STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_NOT_ENERGY = "not_energy"
STATUS_ERROR = "error"
_READINGS_KNOWN = (STATUS_OK, STATUS_MISSING)

PERIOD_TODAY = "today"
PERIOD_MONTH = "month"
PERIOD_YEAR = "year"

_SOURCE_OPTIONS = (
    (IMPORT, CONF_GRID_METER_IMPORT_STATISTIC),
    (EXPORT, CONF_GRID_METER_EXPORT_STATISTIC),
)
_OIG_COUNTERS = {IMPORT: "ac_in_ac_ad", EXPORT: "ac_in_ac_pd"}

HourSeries = Dict[datetime, float]
FetchResult = Tuple[Dict[str, HourSeries], Dict[str, str]]
FetchFunc = Callable[[List[str], datetime, datetime], Awaitable[FetchResult]]
QuarterFetchFunc = Callable[[str, date, date], Awaitable[Dict[str, cez_pnd.QuarterSeries]]]


def configured_sources(options: Mapping[str, Any]) -> Dict[str, str]:
    """Flow -> distributor statistic ID for the flows the user configured."""
    sources: Dict[str, str] = {}
    for flow, key in _SOURCE_OPTIONS:
        value = str(options.get(key) or "").strip()
        if value:
            sources[flow] = value
    return sources


def oig_statistic_id(box_id: str, flow: str) -> str:
    """Statistic of the box's own daily grid counter for ``flow``."""
    return f"sensor.oig_{box_id}_{_OIG_COUNTERS[flow]}"


def _row_hour(start: Any) -> Optional[datetime]:
    if isinstance(start, (int, float)):
        return floor_hour(datetime.fromtimestamp(start, tz=timezone.utc))
    if isinstance(start, datetime):
        return floor_hour(start if start.tzinfo else start.replace(tzinfo=timezone.utc))
    return None


def parse_change_rows(rows: Iterable[Mapping[str, Any]]) -> HourSeries:
    """Hourly ``change`` rows -> ``{UTC hour: kWh}``; a negative change counts as 0."""
    series: HourSeries = {}
    for row in rows:
        hour = _row_hour(row.get("start"))
        change = row.get("change")
        if hour is None or change is None:
            continue
        series[hour] = max(0.0, float(change))
    return series


def read_hourly_energy(
    hass: HomeAssistant, statistic_ids: List[str], start: datetime, end: datetime
) -> FetchResult:
    """Executor job: hourly kWh per statistic plus a status for each ID."""
    from homeassistant.components.recorder.statistics import (
        get_metadata,
        statistics_during_period,
    )
    from homeassistant.util.unit_conversion import EnergyConverter

    wanted = set(statistic_ids)
    metadata = get_metadata(hass, statistic_ids=wanted)
    status: Dict[str, str] = {}
    usable = set()
    for statistic_id in wanted:
        meta = metadata.get(statistic_id)
        if meta is None:
            status[statistic_id] = STATUS_MISSING
        elif meta[1].get("unit_of_measurement") not in EnergyConverter.VALID_UNITS:
            status[statistic_id] = STATUS_NOT_ENERGY
        else:
            status[statistic_id] = STATUS_OK
            usable.add(statistic_id)
    if not usable:
        return {}, status
    rows = statistics_during_period(
        hass, start, end, usable, "hour", {"energy": "kWh"}, {"change"}
    )
    return {sid: parse_change_rows(rows.get(sid, [])) for sid in usable}, status


@dataclass(frozen=True)
class FlowView:
    """Refresh result for one flow (import or export)."""

    flow: str
    statistic_id: str
    oig_statistic_id: str
    status: str
    report: Optional[FlowReport]
    # Hours this month priced from the distributor's quarter-hours.
    quarter_hours: int = 0
    # Days whose readings changed at the latest refresh that changed anything.
    recalculated_days: Tuple[date, ...] = ()
    recalculated_at: Optional[datetime] = None


@dataclass(frozen=True)
class MeteringSnapshot:
    computed_at: datetime
    flows: Dict[str, FlowView]


class GridMeteringManager:
    """Owns the distributor refresh, the cost ledger and the sensors' snapshot."""

    def __init__(
        self,
        hass: HomeAssistant,
        box_id: str,
        sources: Mapping[str, str],
        *,
        store: Optional[Any] = None,
        fetch: Optional[FetchFunc] = None,
        quarter_fetch: Optional[QuarterFetchFunc] = None,
    ) -> None:
        self.hass = hass
        self.box_id = box_id
        self.sources: Dict[str, str] = dict(sources)
        self.ledger = GridCostLedger()
        self.snapshot: Optional[MeteringSnapshot] = None
        self._store = store or Store(hass, STORE_VERSION, STORE_KEY.format(box_id=box_id))
        self._fetch: FetchFunc = fetch or self._fetch_from_recorder
        self._quarter_fetch: QuarterFetchFunc = quarter_fetch or self._quarters_from_cez_pnd
        # Flow -> EAN for cez_pnd sources, whose quarter-hours can be read.
        self._eans: Dict[str, str] = {
            flow: ean
            for flow, statistic_id in self.sources.items()
            if (ean := cez_pnd.ean_for(statistic_id, flow)) is not None
        }
        self._distributor: Dict[str, HourSeries] = {}
        self._recalculated: Dict[str, Tuple[datetime, Tuple[date, ...]]] = {}
        self._listeners: List[Callable[[], None]] = []
        self._unsubs: List[Callable[[], None]] = []
        self._pending: List[Tuple[datetime, CostDelta]] = []
        self._loaded = False
        self._stopped = False
        self._event_refresh: Optional[Callable[[], None]] = None
        self._refresh_lock = asyncio.Lock()

    @property
    def tz(self) -> Any:
        return dt_util.get_default_time_zone()

    # --- lifecycle ---------------------------------------------------------

    async def async_start(self) -> None:
        """Load the ledger, then refresh every hour and once shortly after start."""
        await self.async_load()
        if self._stopped:  # entry unloaded while the ledger was loading
            return
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._scheduled_refresh, minute=REFRESH_MINUTE, second=0
            )
        )
        self._unsubs.append(
            async_call_later(
                self.hass, STARTUP_REFRESH_DELAY_SECONDS, self._scheduled_refresh
            )
        )
        if self._eans:
            self._unsubs.append(
                self.hass.bus.async_listen(
                    cez_pnd.EVENT_INTERVALS_UPDATED, self._on_intervals_updated
                )
            )

    async def async_load(self) -> None:
        try:
            data = await self._store.async_load()
        except Exception as err:  # corrupt file: start empty, never block setup
            _LOGGER.warning("Grid metering ledger not loaded: %s", err)
            data = None
        self.ledger = GridCostLedger.from_dict(data)
        for when, delta in self._pending:
            self.ledger.record(when, delta)
        self._pending.clear()
        self._loaded = True

    async def async_stop(self) -> None:
        self._stopped = True
        while self._unsubs:
            self._unsubs.pop()()
        if self._event_refresh is not None:
            self._event_refresh()
            self._event_refresh = None
        if self._loaded:
            await self._store.async_save(self.ledger.to_dict())

    async def _scheduled_refresh(self, _now: Any = None) -> None:
        if self._stopped:
            return
        await self.async_refresh()

    @callback
    def _on_intervals_updated(self, event: Event) -> None:
        """cez_pnd stored new readings for one of our meters: recalculate soon."""
        if self._stopped or str(event.data.get("ean")) not in self._eans.values():
            return
        if self._event_refresh is not None:
            self._event_refresh()
        self._event_refresh = async_call_later(
            self.hass, EVENT_REFRESH_DELAY_SECONDS, self._scheduled_refresh
        )

    # --- listeners ---------------------------------------------------------

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _notify(self) -> None:
        # A copy: a listener may remove itself while being called.
        for listener in self._listeners[:]:
            try:
                listener()
            except Exception as err:
                _LOGGER.debug("Grid metering listener failed: %s", err)

    # --- grid cost ledger --------------------------------------------------

    @callback
    def record_cost(self, when: datetime, delta: CostDelta) -> None:
        """Book one integration step of the OIG grid cost sensors.

        Not saved here: steps come every few seconds and the store's delayed
        save would keep postponing the write. The hourly refresh and the unload
        save the ledger.
        """
        if not self._loaded:
            if len(self._pending) < _MAX_PENDING_STEPS:
                self._pending.append((when, delta))
            return
        self.ledger.record(when, delta)

    def _schedule_save(self) -> None:
        self._store.async_delay_save(self.ledger.to_dict, SAVE_DELAY_SECONDS)

    def period_start(self, period: str, now: datetime) -> datetime:
        today = now.astimezone(self.tz).date()
        if period == PERIOD_TODAY:
            first = today
        elif period == PERIOD_MONTH:
            first = month_start(today)
        else:
            first = today.replace(month=1, day=1)
        return local_midnight_utc(first, self.tz)

    def cost_correction(
        self, flow: str, period: str, now: Optional[datetime] = None
    ) -> Optional[Correction]:
        """Distributor minus OIG money for ``period`` so far; None without a source."""
        if flow not in self.sources or not self._loaded:
            return None
        now = now or dt_util.utcnow()
        return self.ledger.correction(flow, self.period_start(period, now), now, self.tz)

    # --- refresh -----------------------------------------------------------

    async def _fetch_from_recorder(
        self, statistic_ids: List[str], start: datetime, end: datetime
    ) -> FetchResult:
        from homeassistant.helpers.recorder import get_instance

        return await get_instance(self.hass).async_add_executor_job(
            read_hourly_energy, self.hass, statistic_ids, start, end
        )

    async def _quarters_from_cez_pnd(
        self, ean: str, first: date, last: date
    ) -> Dict[str, cez_pnd.QuarterSeries]:
        return await cez_pnd.async_read_quarters(self.hass, ean, first, last)

    async def _read_quarters(self, now: datetime) -> Dict[str, cez_pnd.QuarterSeries]:
        """Stored quarter-hours of the refresh window, per flow; {} when unavailable."""
        today = now.astimezone(self.tz).date()
        first = previous_month_start(today)
        last = today - timedelta(days=1)
        quarters: Dict[str, cez_pnd.QuarterSeries] = {}
        for ean in sorted(set(self._eans.values())):
            try:
                data = await self._quarter_fetch(ean, first, last)
            except Exception as err:  # older fork, cez_pnd busy or not loaded
                _LOGGER.debug("cez_pnd quarter-hours not read: %s", err)
                continue
            for flow, flow_ean in self._eans.items():
                if flow_ean == ean:
                    quarters[flow] = data.get(flow, {})
        return quarters

    async def async_refresh(self, now: Optional[datetime] = None) -> Optional[MeteringSnapshot]:
        """Re-read this and the previous month and recalculate everything."""
        async with self._refresh_lock:
            now = now or dt_util.utcnow()
            window_start = local_midnight_utc(
                previous_month_start(now.astimezone(self.tz).date()), self.tz
            )
            ids = list(self.sources.values()) + [
                oig_statistic_id(self.box_id, flow) for flow in self.sources
            ]
            try:
                series, status = await self._fetch(ids, window_start, now)
            except Exception as err:
                _LOGGER.warning("Grid meter statistics not read: %s", err)
                return self.snapshot
            quarters = await self._read_quarters(now)
            flows = {
                flow: self._refresh_flow(
                    flow,
                    series,
                    status,
                    quarters.get(flow, {}),
                    (window_start, now),
                )
                for flow in self.sources
            }
            if self._loaded:
                self.ledger.compact(window_start, self.tz)
                self._schedule_save()
            self.snapshot = MeteringSnapshot(computed_at=now, flows=flows)
        self._notify()
        return self.snapshot

    def _refresh_flow(
        self,
        flow: str,
        series: Mapping[str, HourSeries],
        status: Mapping[str, str],
        quarters: cez_pnd.QuarterSeries,
        window: Tuple[datetime, datetime],
    ) -> FlowView:
        window_start, now = window
        statistic_id = self.sources[flow]
        oig_id = oig_statistic_id(self.box_id, flow)
        source_status = status.get(statistic_id, STATUS_ERROR)
        recalculated: List[date] = []
        if source_status in _READINGS_KNOWN or quarters:
            # A statistic that does not exist yet (cez_pnd not imported) simply
            # has no readings; a wrong unit or a failed read tells us nothing.
            distributor = with_quarter_sums(series.get(statistic_id, {}), quarters)
            recalculated = self._remember_readings(flow, distributor)
            if self._loaded:
                self.ledger.apply_distributor(
                    flow, distributor, window_start, now + HOUR, quarters
                )
        else:
            distributor = self._distributor.get(flow, {})
        if recalculated:
            self._recalculated[flow] = (now, tuple(recalculated))
            _LOGGER.info(
                "Distributor %s readings changed for %s; days recalculated",
                flow,
                ", ".join(day.isoformat() for day in recalculated),
            )
        recalculated_at, recalculated_days = self._recalculated.get(flow, (None, ()))
        report = build_flow_report(series.get(oig_id, {}), distributor, now, self.tz)
        month_begin = local_midnight_utc(month_start(now.astimezone(self.tz).date()), self.tz)
        return FlowView(
            flow=flow,
            statistic_id=statistic_id,
            oig_statistic_id=oig_id,
            status=source_status,
            report=report,
            quarter_hours=sum(1 for hour in quarters if hour >= month_begin),
            recalculated_days=recalculated_days,
            recalculated_at=recalculated_at,
        )

    def _remember_readings(self, flow: str, readings: HourSeries) -> List[date]:
        """Keep the readings; return days that changed since the previous refresh.

        The first refresh after start has nothing to compare with and reports
        no days: everything is calculated from scratch anyway.
        """
        previous = self._distributor.get(flow)
        self._distributor[flow] = dict(readings)
        if previous is None:
            return []
        return changed_days(previous, readings, self.tz)


def find_manager(coordinator: Any) -> Optional[GridMeteringManager]:
    manager = getattr(coordinator, "grid_metering", None)
    return manager if isinstance(manager, GridMeteringManager) else None
