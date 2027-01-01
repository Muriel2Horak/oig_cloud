from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple, TypedDict

from .types import (
    DEFAULT_CHARGE_EFFICIENCY,
    DEFAULT_EFFICIENCY,
    INTERVAL_MINUTES,
)

# Storing then re-extracting energy incurs both the charge and discharge losses.
# This mirrors the global simulation constants.
DEFAULT_ROUND_TRIP_EFFICIENCY: float = DEFAULT_EFFICIENCY * DEFAULT_CHARGE_EFFICIENCY


class IntervalData(TypedDict):
    """Data for a single planning interval.

    Attributes:
        index: Interval index in the planning timeline
    """

    index: int


@dataclass
class PlannerInputs:
    """All dynamic inputs required by the economic planner."""

    current_soc_kwh: float
    max_capacity_kwh: float
    hw_min_kwh: float
    planning_min_percent: float
    charge_rate_kw: float
    intervals: List[IntervalData]
    prices: List[float]
    solar_forecast: List[float]
    load_forecast: List[float]
    # Export price per interval (CZK/kWh, may be negative). Exported solar earns
    # this in the objective; None treats export as worthless.
    export_prices: Optional[List[float]] = None
    # Mode the box is in right now (live sensor). Leaving it costs a switch; any
    # mode other than Home 1 / Home UPS has to be left anyway, so it costs none.
    current_mode: Optional[int] = None
    # Wear per kWh taken out of the battery (CZK/kWh). Fed from the battery cycle
    # cost option; 0 leaves wear out of the objective.
    battery_wear_czk_per_kwh: float = 0.0
    # Per slot, may Home UPS charge from the grid here? False where the main
    # breaker belongs to the car or the boiler (planning.flex_loads). None
    # allows every slot. The hard minimum still wins: where Home 1 would end
    # below it, UPS stays the legal action.
    ups_allowed: Optional[List[bool]] = None
    # Per slot, must the box be in Home UPS? True where the car on the box's
    # backup output charges: in Home 1 the inverter would feed it from the
    # battery and overload (ev.backup_guard). Wins over ups_allowed.
    ups_required: Optional[List[bool]] = None
    # Optimizer actions. Defaults to the historical Home 1 / Home UPS pair.
    action_set: Set[str] = field(default_factory=lambda: {"discharge", "charge"})
    # Maximum battery energy exported to the grid in one slot; solar export is
    # still handled by the ordinary Home 1 physics.
    export_kwh_per_slot: float = 0.0
    # Cost each time the proxy changes bat_min into or out of HOLD.
    bat_min_change_cost_czk: float = 0.0
    # What the executor is doing before the first slot ("hold" while it holds a
    # raised bat_min). None: no HOLD in progress.
    current_battery_action: Optional[str] = None
    # Energy wanted in the battery at the end of each interval (kWh, 0 = none),
    # e.g. a full battery ahead of a storm. Unlike the planning minimum it may be
    # out of reach; the plan then gets as close as the charge rate allows.
    reserve_kwh: Optional[List[float]] = None

    @property
    def planning_min_kwh(self) -> float:
        return self.max_capacity_kwh * (self.planning_min_percent / 100.0)

    @property
    def charge_rate_per_interval(self) -> float:
        return self.charge_rate_kw * (INTERVAL_MINUTES / 60.0)

    def _optional_series(self) -> List[Optional[Sequence[object]]]:
        return [self.export_prices, self.reserve_kwh, self.ups_allowed, self.ups_required]

    def _optional_series_match(self, n_intervals: int) -> bool:
        given = [s for s in self._optional_series() if s is not None]
        return all(len(series) == n_intervals for series in given)

    def __post_init__(self) -> None:
        if self.max_capacity_kwh <= 0:
            raise ValueError("Max capacity must be positive")

        if self.current_soc_kwh <= 0:
            raise ValueError("Current SOC must be positive")

        if self.current_soc_kwh > self.max_capacity_kwh:
            raise ValueError("Current SOC exceeds capacity")

        if self.charge_rate_kw <= 0:
            raise ValueError("Charge rate must be positive")

        if self.planning_min_percent > 100:
            raise ValueError("Planning min percent cannot exceed 100")

        if self.planning_min_kwh < self.hw_min_kwh:
            raise ValueError("Planning min < HW min")

        n_intervals = len(self.intervals)
        if (
            len(self.prices) != n_intervals
            or len(self.solar_forecast) != n_intervals
            or len(self.load_forecast) != n_intervals
        ):
            raise ValueError("Forecast lengths must match intervals count")

        if any(solar < 0 for solar in self.solar_forecast):
            raise ValueError("Solar forecast cannot be negative")

        if any(load < 0 for load in self.load_forecast):
            raise ValueError("Load forecast cannot be negative")

        if not self._optional_series_match(n_intervals):
            raise ValueError("Forecast lengths must match intervals count")

        if not (0.0 <= self.battery_wear_czk_per_kwh < float("inf")):
            raise ValueError("Battery wear must be a finite, non-negative cost")

        self._validate_actions()

    def _validate_actions(self) -> None:
        valid_actions = {"discharge", "charge", "hold", "export"}
        if not self.action_set or not self.action_set <= valid_actions:
            raise ValueError("Action set must contain valid battery actions")
        if self.current_battery_action not in valid_actions | {None}:
            raise ValueError("Current battery action must be a valid battery action")
        if not (0.0 <= self.export_kwh_per_slot < float("inf")):
            raise ValueError("Export limit must be finite and non-negative")
        if not (0.0 <= self.bat_min_change_cost_czk < float("inf")):
            raise ValueError("bat_min change cost must be finite and non-negative")


@dataclass
class SimulatedState:
    """Battery and grid state for one simulated interval."""

    interval_index: int
    soc_kwh: float
    solar_kwh: float
    load_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    cost_czk: float
    mode: int
    # Action is distinct from box mode: hold/export/discharge all run Home 1.
    battery_action: str = "discharge"
    # Battery energy sold to the grid, excluding any PV surplus export.
    battery_export_kwh: float = 0.0


@dataclass
class CriticalMoment:
    """Moment where predicted SOC falls below planning minimum."""

    type: str
    interval: int
    deficit_kwh: float
    intervals_needed: int
    must_start_charging: int
    soc_kwh: Optional[float] = None
    # For EXPENSIVE_IMPORT moments: the all-in price at the expensive interval,
    # used by the economic η-gate during displacement. None for PLANNING_MIN.
    price_czk: Optional[float] = None


@dataclass
class Decision:
    """Economic decision for a critical moment and selected strategy."""

    moment: CriticalMoment
    strategy: str
    cost: float
    charge_intervals: List[int] = field(default_factory=list)
    alternatives: Optional[List[Tuple[str, float]]] = None
    reason: Optional[str] = None
    # The figures behind the reason, published as they are in the decision trace.
    evidence: Dict[str, Optional[float]] = field(default_factory=dict)


@dataclass
class PlannerResult:
    """Final planner output with selected modes and simulation trajectory."""

    modes: List[int]
    states: List[SimulatedState]
    total_cost: float
    decisions: List[Decision] = field(default_factory=list)
    # Per slot, what Home 1 would cost instead of the planned UPS; None elsewhere.
    # Everything the plan weighs is in it: losses, wear, switches, end-of-plan value.
    home1_extra_costs: List[Optional[float]] = field(default_factory=list)
