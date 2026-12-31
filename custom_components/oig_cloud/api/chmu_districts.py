"""Which ČHMÚ warning district (ORP) a place lies in.

ČHMÚ addresses its warnings by district code (CISORP) and sends no geometry, so
matching a warning to a home needs the district boundaries. They are bundled:
the coordinates of the home never leave Home Assistant.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_DATA_FILE = Path(__file__).resolve().parents[1] / "data" / "chmu_districts.json"
# The boundaries are simplified district by district, so slivers between two
# neighbours belong to neither. A point in one goes to the nearest boundary; a
# point farther away than this is abroad.
_MAX_GAP_KM = 1.0
_KM_PER_DEGREE_LAT = 111.2
_KM_PER_DEGREE_LON = 71.5  # at 50° N

Ring = List[Tuple[float, float]]


@lru_cache(maxsize=1)
def _load_districts() -> Dict[str, List[Ring]]:
    raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    scale = float(raw["scale"])
    return {
        code: [
            [(ring[i] / scale, ring[i + 1] / scale) for i in range(0, len(ring), 2)]
            for ring in district["rings"]
        ]
        for code, district in raw["districts"].items()
    }


def _crossings(lon: float, lat: float, ring: Ring) -> int:
    count = 0
    for (lon1, lat1), (lon2, lat2) in zip(ring, ring[1:]):
        if (lat1 > lat) != (lat2 > lat):
            count += lon < (lon2 - lon1) * (lat - lat1) / (lat2 - lat1) + lon1
    return count


def _distance_km(lon: float, lat: float, ring: Ring) -> float:
    best = float("inf")
    for (lon1, lat1), (lon2, lat2) in zip(ring, ring[1:]):
        ax = (lon1 - lon) * _KM_PER_DEGREE_LON
        ay = (lat1 - lat) * _KM_PER_DEGREE_LAT
        dx = (lon2 - lon1) * _KM_PER_DEGREE_LON
        dy = (lat2 - lat1) * _KM_PER_DEGREE_LAT
        length_sq = dx * dx + dy * dy
        along = -(ax * dx + ay * dy) / length_sq if length_sq else 0.0
        along = min(1.0, max(0.0, along))
        best = min(best, (ax + along * dx) ** 2 + (ay + along * dy) ** 2)
    return best**0.5


@lru_cache(maxsize=4)
def find_district(latitude: float, longitude: float) -> Optional[str]:
    """CISORP code of the district, or None outside Czechia.

    Reads the bundled file on first use: call it in an executor.
    """
    districts = _load_districts()
    for code, rings in districts.items():
        # Holes are rings too: an enclave is crossed twice and stays outside.
        if sum(_crossings(longitude, latitude, ring) for ring in rings) % 2:
            return code
    distance, code = min(
        (min(_distance_km(longitude, latitude, ring) for ring in rings), code)
        for code, rings in districts.items()
    )
    return code if distance <= _MAX_GAP_KM else None
