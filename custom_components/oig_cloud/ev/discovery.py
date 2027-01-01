"""Find the car's and the charger's entities on any install, any integration.

Nothing here knows a brand. Each role (SoC, plug, limit, switch, ...) is
matched on what Home Assistant says about an entity: its domain, device class,
unit, value range and words in its id and name (Czech, English, German), plus
the device it belongs to: a device with a plug sensor or a range is a car, a
device with a charging power and a current setting is a charger. The setup
wizard shows the best candidates per role with the reasons (short codes the
dashboard translates), and the user confirms; nothing is saved here.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROLE_SOC = "ev_soc_entity"
ROLE_PLUGGED = "ev_plugged_entity"
ROLE_LIMIT = "ev_charge_limit_entity"
ROLE_POWER = "ev_charger_power_entity"
ROLE_SWITCH = "ev_switch_entity"
ROLE_CURRENT = "ev_current_entity"
ROLE_CLIMATE = "ev_climate_entity"
ROLE_WINDOW = "ev_window_heating_entity"
ROLE_OUTSIDE = "ev_outside_temp_entity"
ROLES = (
    ROLE_SOC, ROLE_PLUGGED, ROLE_LIMIT, ROLE_POWER, ROLE_SWITCH,
    ROLE_CURRENT, ROLE_CLIMATE, ROLE_WINDOW, ROLE_OUTSIDE,
)
MAX_CANDIDATES = 3

_CAR = ("car", "vehicle", "auto", "vozidl", "fahrzeug", "range", "dojezd", "odometer", "najeto", "mileage")
_CHARGER = ("charger", "wallbox", "evse", "nabijeck", "nabijec", "wallbe", "ocpp", "laden", "wall_box", "charge_point", "chargepoint")
_CHARGE = ("charg", "nabij", "laden", "lade")
_PAUSE = ("pause", "resume", "pozastav", "pokrac", "stop", "start", "enable", "allow", "povol")
_LIMIT = ("limit", "target", "cil", "max_soc", "ziel", "charge_level")
_CURRENT = ("current", "proud", "amp", "strom")
_WINDOW = ("window", "okn", "defrost", "scheiben", "rozmraz")
_OUTSIDE = ("outdoor", "outside", "venkov", "aussen", "exterior", "ambient")
_SOC = ("soc", "battery", "baterie", "akku", "state_of_charge", "stav_nabiti", "level")
_PLUG = ("plug", "cable", "kabel", "pripoj", "connected", "stecker")


def _norm(text: Any) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "").lower())
    return re.sub(r"[^a-z0-9]+", "_", "".join(c for c in raw if not unicodedata.combining(c)))


def _has(text: str, words: Sequence[str]) -> bool:
    return any(w in text for w in words)


def _float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


@dataclass(frozen=True)
class EntityInfo:
    entity_id: str
    state: Any
    attributes: Mapping[str, Any]
    name: str = ""
    device_id: Optional[str] = None
    device_name: str = ""
    platform: str = ""

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]

    @property
    def text(self) -> str:
        return _norm(f"{self.entity_id} {self.name}")

    @property
    def device_text(self) -> str:
        return _norm(f"{self.device_name} {self.platform}")


@dataclass
class Candidate:
    entity_id: str
    name: str
    device: str
    score: float
    reasons: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "name": self.name,
            "device": self.device,
            "score": round(self.score, 1),
            "reasons": list(self.reasons),
        }


def _unit(e: EntityInfo) -> str:
    return str(e.attributes.get("unit_of_measurement") or "")


def _device_points(e: EntityInfo) -> Tuple[int, int]:
    """How much one entity says its device is a car, and a charger."""
    cls = e.attributes.get("device_class")
    text = e.text + "_" + e.device_text
    car = charger = 0
    if e.domain == "binary_sensor" and cls == "plug":
        car += 2
    if cls == "distance" or _has(text, ("range", "dojezd", "odometer", "najeto")):
        car += 2
    if e.domain in ("lock", "device_tracker") and _has(text, _CAR):
        car += 1
    if e.domain == "climate" and _has(e.device_text, _CAR):
        car += 1
    if e.domain == "number" and _unit(e) == "A" and _has(text, _CURRENT):
        charger += 2
    if _has(e.device_text, _CHARGER):
        charger += 3
    return car, charger


def _device_kinds(entities: Sequence[EntityInfo]) -> Dict[str, str]:
    """``car`` / ``charger`` per device id, from what the device's entities are."""
    points: Dict[str, Tuple[int, int]] = {}
    for e in entities:
        if not e.device_id:
            continue
        car, charger = _device_points(e)
        car_before, charger_before = points.get(e.device_id, (0, 0))
        points[e.device_id] = (car_before + car, charger_before + charger)
    return {
        device: "car" if car > charger else "charger"
        for device, (car, charger) in points.items()
        if car or charger  # a device nothing speaks for is neither
    }


@dataclass
class _Rating:
    """Points of one entity for one role, with the reasons shown to the user."""

    points: float = 0.0
    reasons: List[str] = field(default_factory=list)

    def add(self, points: float, reason: str) -> None:
        self.points += points
        self.reasons.append(reason)


# One rater per role: the rating, or None when the entity cannot have the role.


def _rate_soc(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    text = e.text
    if e.domain != "sensor" or _unit(e) != "%":
        return None
    value = _float(e.state)
    if value is not None and not 0 <= value <= 100:
        return None
    if _has(text, _LIMIT) or _has(text, ("fuel", "palivo", "tank")):
        return None
    rating = _Rating()
    if e.attributes.get("device_class") == "battery":
        rating.add(3, "class_battery")
    if _has(text, _SOC):
        rating.add(2, "name_soc")
    if kind == "car":
        rating.add(4, "device_car")
    elif kind == "charger":
        rating.add(1, "device_charger")
    return rating


def _rate_plugged(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    if e.domain != "binary_sensor":
        return None
    rating = _Rating()
    if e.attributes.get("device_class") == "plug":
        rating.add(4, "class_plug")
    if _has(e.text, _PLUG):
        rating.add(2, "name_plug")
    if kind == "car":
        rating.add(2, "device_car")
    elif kind == "charger":
        rating.add(2, "device_charger")
    return rating


def _rate_limit(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    if e.domain != "number":
        return None
    high = _float(e.attributes.get("max"))
    if _unit(e) != "%" or (high is not None and high > 100):
        return None
    rating = _Rating()
    if _has(e.text, _LIMIT) or _has(e.text, _CHARGE):
        rating.add(3, "name_limit")
    if e.attributes.get("device_class") == "battery":
        rating.add(1, "class_battery")
    if kind == "car":
        rating.add(3, "device_car")
    return rating


def _rate_power(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    text = e.text
    if e.domain != "sensor" or _unit(e) not in ("kW", "W"):
        return None
    rating = _Rating()
    if e.attributes.get("device_class") == "power":
        rating.add(1, "class_power")
    if _has(text, _CHARGE):
        rating.add(2, "name_power")
    if kind == "charger":
        rating.add(4, "device_charger")
    elif kind == "car":
        rating.add(2, "device_car")
    if _has(text, ("max", "available", "dostup", "offered")):
        rating.points -= 3
    if _has(text, ("export", "discharg", "vybit")):
        rating.points -= 2
    return rating


def _rate_switch(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    text = e.text
    if e.domain not in ("switch", "input_boolean"):
        return None
    if not _has(text, _CHARGE) and not _has(text, _PAUSE):
        return None
    if _has(text, ("unlock", "odemkn", "reduced", "snizen", "lock", "timer", "casov", "schedule",
                   "pre_release", "beta", "update")):
        return None
    rating = _Rating()
    if _has(text, _CHARGE):
        rating.add(2, "name_charging")
    if _has(text, _PAUSE):
        rating.add(2, "name_pause")
    if _has(text, ("availab", "dostupn")):
        rating.points -= 1.5  # takes the whole charger out of service, not just the charge
    if kind == "charger":
        rating.add(4, "device_charger_fast")
    elif kind == "car":
        rating.add(2, "device_car_cloud")
    return rating


def _rate_current(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    text = e.text
    if e.domain != "number" or _unit(e) != "A":
        return None
    high = _float(e.attributes.get("max"))
    if high is not None and not 6 <= high <= 80:
        return None
    if _has(text, ("icp", "breaker", "jistic", "main", "household")):
        return None
    rating = _Rating()
    if _has(text, _CURRENT) or _has(text, _CHARGE):
        rating.add(2, "name_current")
    if kind == "charger":
        rating.add(4, "device_charger")
    return rating


def _rate_climate(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    if e.domain != "climate":
        return None
    rating = _Rating()
    if kind == "car":
        rating.add(5, "device_car")
    elif _has(e.text, _CAR) or _has(e.device_text, _CAR):
        rating.add(2, "name_car")
    else:
        return None
    return rating


def _rate_window(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    if e.domain != "switch" or not _has(e.text, _WINDOW):
        return None
    rating = _Rating()
    rating.add(3, "name_window")
    if kind == "car":
        rating.add(3, "device_car")
    return rating


def _rate_outside(e: EntityInfo, kind: Optional[str]) -> Optional[_Rating]:
    rating = _Rating()
    if e.domain == "weather":
        if _float(e.attributes.get("temperature")) is None:
            return None
        rating.add(2, "weather_temperature")
        return rating
    if e.domain != "sensor" or e.attributes.get("device_class") != "temperature":
        return None
    if not _has(e.text, _OUTSIDE):
        return None
    rating.add(4, "outdoor_temperature")
    if kind == "car":
        rating.points -= 1  # the car's own reading is warm in a garage
    return rating


_RATERS: Dict[str, Callable[[EntityInfo, Optional[str]], Optional[_Rating]]] = {
    ROLE_SOC: _rate_soc,
    ROLE_PLUGGED: _rate_plugged,
    ROLE_LIMIT: _rate_limit,
    ROLE_POWER: _rate_power,
    ROLE_SWITCH: _rate_switch,
    ROLE_CURRENT: _rate_current,
    ROLE_CLIMATE: _rate_climate,
    ROLE_WINDOW: _rate_window,
    ROLE_OUTSIDE: _rate_outside,
}


def _score(role: str, e: EntityInfo, kind: Optional[str]) -> Optional[Candidate]:
    rater = _RATERS.get(role)
    rating = rater(e, kind) if rater is not None else None
    if rating is None:
        return None
    if str(e.state) in ("unavailable", "unknown") and role not in (ROLE_CLIMATE,):
        rating.add(-2, "unavailable")
    if rating.points <= 0:
        return None
    return Candidate(e.entity_id, e.name or e.entity_id, e.device_name, rating.points, rating.reasons)


def discover(
    entities: Iterable[EntityInfo], *, own_prefix: str = "oig_", own_platform: str = "oig_cloud"
) -> Dict[str, Any]:
    """Best candidates per role and a suggested control mode."""
    usable = [
        e for e in entities
        if not e.entity_id.split(".", 1)[-1].startswith(own_prefix) and not e.platform.startswith(own_platform.split("_")[0])
    ]
    kinds = _device_kinds(usable)
    roles: Dict[str, List[dict]] = {}
    for role in ROLES:
        found = [
            c for c in (_score(role, e, kinds.get(e.device_id or "")) for e in usable) if c
        ]
        found.sort(key=lambda c: (-c.score, c.entity_id))
        roles[role] = [c.as_dict() for c in found[:MAX_CANDIDATES]]
    switch = roles[ROLE_SWITCH][0] if roles[ROLE_SWITCH] else None
    mode = "none"
    if switch is not None:
        switch_info = next((e for e in usable if e.entity_id == switch["entity_id"]), None)
        kind = kinds.get(switch_info.device_id or "") if switch_info else None
        mode = "car" if kind == "car" else "wallbox"
    switch_id = _norm(switch["entity_id"]) if switch is not None else ""
    inverted = _has(switch_id, ("pause", "pozastav")) and not _has(switch_id, ("resume", "pokrac"))
    return {"roles": roles, "control_mode": mode, "switch_inverted": inverted}


def entities_from_hass(hass: Any) -> List[EntityInfo]:
    """Every state with its registry name and device (none without registry)."""
    ent_reg: Any = None
    dev_reg: Any = None
    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
    except Exception:  # pragma: no cover - registry always present in HA
        ent_reg = dev_reg = None
    result: List[EntityInfo] = []
    for state in hass.states.async_all():
        entry = ent_reg.async_get(state.entity_id) if ent_reg is not None else None
        device = dev_reg.async_get(entry.device_id) if entry is not None and entry.device_id and dev_reg else None
        result.append(
            EntityInfo(
                entity_id=state.entity_id,
                state=state.state,
                attributes=dict(state.attributes),
                name=str(state.attributes.get("friendly_name") or ""),
                device_id=entry.device_id if entry is not None else None,
                device_name=str((device.name_by_user or device.name) if device else ""),
                platform=str(entry.platform if entry is not None else ""),
            )
        )
    return result
