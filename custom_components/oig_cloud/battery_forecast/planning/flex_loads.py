"""Car, boiler and home battery against one PV surplus and one main breaker.

By default the car and the boiler hang on the box's non-backup circuit. The
battery then never feeds them: they draw from the grid side, where they meet
the battery's grid charging under one main breaker. (The reference install
looked like that, but the 11 kW on ``acinb`` was measured while the box had
its bypass on; the wallbox there is on the backup output. With
``ev_on_backup`` every car slot must be Home UPS, ``ups_required``, see
``ev.backup_guard``.)

Two resources are shared, each in priority order:

* **The breaker.** Per phase, the house (backup load, counted as grid draw: in
  Home UPS it is) and the reserve come off first, then each consumer in
  ``priority`` order. A three-phase car gets the room of the most loaded phase
  on all three; a one-phase boiler lands on the most loaded phase (which phase
  it really is, the planner does not know). The battery's grid charging is a
  block of fixed power, so where it no longer fits after the consumers ranked
  above it, Home UPS is not allowed in that slot. Consumers ranked below the
  battery get the room its UPS slots leave.
* **The PV surplus.** By default it goes where the box sends it: backup load,
  then battery, then the grid side, where the car and the boiler take it
  before export. The car and the boiler then get the surplus left after the
  battery (``surplus_after_battery_kwh``). With ``pv_battery_first`` off, they
  take it by ``priority`` before the battery, and the battery plan is given
  only what they leave. The box does not do that by itself (no Home mode
  sends PV to the non-backup circuit before the battery), so that switch is
  for when the battery's PV charging is steered.

The boiler is a fixed load here: its heating forecast says how much electric
heat it takes in each slot, whatever the source; this module only says which
part the PV surplus covers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Sequence

from ...ev.planner import EvPlan, EvPlanInput, plan_ev_charging
from ...ev.profile import NextNeed

CONSUMER_EV = "ev"
CONSUMER_BOILER = "boiler"
CONSUMER_BATTERY = "battery"
DEFAULT_PRIORITY: tuple[str, ...] = (CONSUMER_EV, CONSUMER_BOILER, CONSUMER_BATTERY)

_EPS = 1e-9


@dataclass(frozen=True)
class GridLimits:
    breaker_a: float
    reserve_a: float = 0.0
    voltage_v: float = 230.0
    phases: int = 3

    @property
    def phase_limit_a(self) -> float:
        return max(0.0, self.breaker_a - self.reserve_a)


@dataclass(frozen=True)
class EvRequest:
    soc_pct: float
    capacity_kwh: float
    charge_limit_pct: float
    max_power_kw: float
    min_power_kw: float
    need: Optional[NextNeed]
    plugged_in: bool = True
    phases: int = 3
    target_mode: str = "need"


@dataclass(frozen=True)
class FlexInputs:
    slot_starts: Sequence[datetime]
    import_prices: Sequence[float]
    export_prices: Sequence[float]
    solar_kwh: Sequence[float]
    backup_load_kwh: Sequence[float]
    surplus_after_battery_kwh: Sequence[float]
    battery_charge_kw: float
    limits: GridLimits
    priority: Sequence[str] = DEFAULT_PRIORITY
    pv_battery_first: bool = True
    ev: Optional[EvRequest] = None
    boiler_electric_kwh: Optional[Sequence[float]] = None
    # Known battery grid charging per slot (kWh) when the battery plan came
    # first; None when this runs before the battery plan.
    battery_ups_kwh: Optional[Sequence[float]] = None
    slot_minutes: int = 15
    # The wallbox hangs on the box's backup output: every slot the car charges
    # in must be Home UPS (ev.backup_guard).
    ev_on_backup: bool = False


@dataclass
class FlexPlan:
    ev_plan: Optional[EvPlan]
    solar_for_battery: List[float]
    ups_allowed: List[bool]
    ev_headroom_kw: List[float] = field(default_factory=list)
    boiler_pv_kwh: List[float] = field(default_factory=list)
    boiler_grid_kwh: List[float] = field(default_factory=list)
    overloaded_slots: List[int] = field(default_factory=list)
    # Slots where the battery plan must be Home UPS: the car charges there on
    # the backup output. Empty when the car is on the non-backup circuit.
    ups_required: List[bool] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "ev": self.ev_plan.as_dict() if self.ev_plan else None,
            "boiler": {
                "pv_kwh": round(sum(self.boiler_pv_kwh), 3),
                "grid_kwh": round(sum(self.boiler_grid_kwh), 3),
            },
            "ups_blocked_slots": [i for i, ok in enumerate(self.ups_allowed) if not ok],
            "overloaded_slots": list(self.overloaded_slots),
            "ups_required_slots": [i for i, req in enumerate(self.ups_required) if req],
        }


class _Phases:
    """Current per phase in one slot."""

    def __init__(self, limits: GridLimits) -> None:
        self.limits = limits
        self.amps = [0.0] * max(1, limits.phases)

    def add_symmetric(self, kw: float, phases: int | None = None) -> None:
        used = min(len(self.amps), max(1, phases or len(self.amps)))
        per_phase = kw * 1000.0 / self.limits.voltage_v / used
        # A load on fewer phases than the grid lands on the most loaded ones.
        order = sorted(range(len(self.amps)), key=lambda p: -self.amps[p])
        for p in order[:used]:
            self.amps[p] += per_phase

    def room_kw(self, phases: int) -> float:
        used = min(len(self.amps), max(1, phases))
        worst = sorted(self.amps, reverse=True)[:used]
        room_a = max(0.0, self.limits.phase_limit_a - max(worst))
        return room_a * self.limits.voltage_v * used / 1000.0

    def fits(self, kw: float) -> bool:
        per_phase = kw * 1000.0 / self.limits.voltage_v / len(self.amps)
        return max(self.amps) + per_phase <= self.limits.phase_limit_a + _EPS

    def overloaded(self) -> bool:
        return max(self.amps) > self.limits.phase_limit_a + _EPS


def _at(values: Optional[Sequence[float]], i: int) -> float:
    if values is None or i >= len(values):
        return 0.0
    return max(0.0, float(values[i] or 0.0))


def _consumer_order(priority: Sequence[str]) -> List[str]:
    order = [c for c in priority if c in (CONSUMER_EV, CONSUMER_BOILER, CONSUMER_BATTERY)]
    for consumer in DEFAULT_PRIORITY:
        if consumer not in order:
            order.append(consumer)
    return order


def _initial_surplus(inputs: FlexInputs, n: int) -> List[float]:
    if inputs.pv_battery_first:
        return [_at(inputs.surplus_after_battery_kwh, i) for i in range(n)]
    return [
        max(0.0, _at(inputs.solar_kwh, i) - _at(inputs.backup_load_kwh, i)) for i in range(n)
    ]


class _Allocation:
    """What is left of the breaker and the PV surplus while consumers take their turn.

    The ``place_*`` methods run in priority order; each sees what the
    consumers placed before it left.
    """

    def __init__(self, inputs: FlexInputs) -> None:
        self.inputs = inputs
        self.n = len(inputs.slot_starts)
        self.hours = inputs.slot_minutes / 60.0
        self.phases = [_Phases(inputs.limits) for _ in range(self.n)]
        for i in range(self.n):
            self.phases[i].add_symmetric(_at(inputs.backup_load_kwh, i) / self.hours)
        self.surplus = _initial_surplus(inputs, self.n)
        self.pv_taken_before_battery = [0.0] * self.n
        self.battery_seen = False
        self.ev_plan: Optional[EvPlan] = None
        self.ev_headroom = [0.0] * self.n
        self.boiler_pv = [0.0] * self.n
        self.boiler_grid = [0.0] * self.n
        self.ups_allowed = [True] * self.n

    def place(self, consumer: str) -> None:
        if consumer == CONSUMER_BATTERY:
            self._place_battery()
        elif consumer == CONSUMER_EV and self.inputs.ev is not None:
            self._place_ev(self.inputs.ev)
        elif consumer == CONSUMER_BOILER and self.inputs.boiler_electric_kwh is not None:
            self._place_boiler(self.inputs.boiler_electric_kwh)

    def _take_pv(self, i: int, wanted: float) -> float:
        got = min(self.surplus[i], max(0.0, wanted))
        self.surplus[i] -= got
        if not self.battery_seen and not self.inputs.pv_battery_first:
            self.pv_taken_before_battery[i] += got
        return got

    def _place_battery(self) -> None:
        self.battery_seen = True
        if self.inputs.battery_ups_kwh is None:
            self._reserve_battery_charging(self.inputs.battery_charge_kw)
        else:
            self._add_known_ups_charging(self.inputs.battery_ups_kwh)

    def _reserve_battery_charging(self, charge_kw: float) -> None:
        for i in range(self.n):
            self.ups_allowed[i] = self.phases[i].fits(charge_kw)
            # Consumers ranked below the battery: count its charging
            # where it is allowed, as the plan may use it there.
            if self.ups_allowed[i]:
                self.phases[i].add_symmetric(charge_kw)

    def _add_known_ups_charging(self, battery_ups_kwh: Sequence[float]) -> None:
        for i in range(self.n):
            ups_kwh = _at(battery_ups_kwh, i)
            if ups_kwh > _EPS:
                self.phases[i].add_symmetric(ups_kwh / self.hours)

    def _place_ev(self, ev: EvRequest) -> None:
        inputs = self.inputs
        self.ev_headroom = [self.phases[i].room_kw(ev.phases) for i in range(self.n)]
        self.ev_plan = plan_ev_charging(
            EvPlanInput(
                slot_starts=list(inputs.slot_starts),
                import_prices=list(inputs.import_prices),
                export_prices=list(inputs.export_prices),
                pv_surplus_kwh=list(self.surplus),
                grid_headroom_kw=self.ev_headroom,
                soc_pct=ev.soc_pct,
                capacity_kwh=ev.capacity_kwh,
                charge_limit_pct=ev.charge_limit_pct,
                max_power_kw=ev.max_power_kw,
                min_power_kw=ev.min_power_kw,
                need=ev.need,
                plugged_in=ev.plugged_in,
                slot_minutes=inputs.slot_minutes,
                target_mode=ev.target_mode,
            )
        )
        for i, (grid_kwh, pv_kwh) in enumerate(
            zip(self.ev_plan.grid_kwh_by_slot(), self.ev_plan.pv_kwh_by_slot())
        ):
            self._take_pv(i, pv_kwh)
            if grid_kwh > _EPS:
                self.phases[i].add_symmetric(grid_kwh / self.hours, ev.phases)

    def _place_boiler(self, electric_kwh: Sequence[float]) -> None:
        for i in range(self.n):
            demand = _at(electric_kwh, i)
            if demand <= _EPS:
                continue
            self.boiler_pv[i] = self._take_pv(i, demand)
            self.boiler_grid[i] = demand - self.boiler_pv[i]
            if self.boiler_grid[i] > _EPS:
                self.phases[i].add_symmetric(self.boiler_grid[i] / self.hours, 1)

    def solar_for_battery(self) -> List[float]:
        solar = self.inputs.solar_kwh
        return [
            max(0.0, float(solar[i]) - self.pv_taken_before_battery[i]) if i < len(solar) else 0.0
            for i in range(self.n)
        ]


def _ups_required_slots(inputs: FlexInputs, ev_plan: Optional[EvPlan], n: int) -> List[bool]:
    """Slots the car charges in on the backup output; empty when it is not there."""
    if not inputs.ev_on_backup or ev_plan is None:
        return []
    charged = [
        grid + pv > _EPS
        for grid, pv in zip(ev_plan.grid_kwh_by_slot(), ev_plan.pv_kwh_by_slot())
    ]
    return [i < len(charged) and charged[i] for i in range(n)]


def plan_flex_loads(inputs: FlexInputs) -> FlexPlan:
    alloc = _Allocation(inputs)
    for consumer in _consumer_order(inputs.priority):
        alloc.place(consumer)

    ups_allowed = alloc.ups_allowed
    ups_required = _ups_required_slots(inputs, alloc.ev_plan, alloc.n)
    if ups_required:
        # The car's slots are Home UPS whatever the breaker says about the
        # battery's charging there: the box lowers that charge current to fit.
        ups_allowed = [allowed or required for allowed, required in zip(ups_allowed, ups_required)]

    return FlexPlan(
        ev_plan=alloc.ev_plan,
        solar_for_battery=alloc.solar_for_battery(),
        ups_allowed=ups_allowed,
        ev_headroom_kw=alloc.ev_headroom,
        boiler_pv_kwh=alloc.boiler_pv,
        boiler_grid_kwh=alloc.boiler_grid,
        overloaded_slots=[i for i in range(alloc.n) if alloc.phases[i].overloaded()],
        ups_required=ups_required,
    )
