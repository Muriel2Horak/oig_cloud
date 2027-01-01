"""A warning is local only where ČHMÚ issued it."""

from __future__ import annotations

import pytest

from custom_components.oig_cloud.api.api_chmu import ChmuApi
from custom_components.oig_cloud.api.chmu_districts import _load_districts, find_district

KLADNO = (50.147, 14.103)


@pytest.mark.parametrize(
    ("place", "code"),
    [
        ((50.0875, 14.4213), "1100"),  # Praha
        (KLADNO, "2109"),
        ((49.690, 14.010), "2120"),  # Příbram
        ((49.195, 16.607), "6203"),  # Brno
        ((50.229, 17.205), "7102"),  # Jeseník
        ((48.200, 16.370), None),  # Vienna
    ],
)
def test_find_district(place, code) -> None:
    assert find_district(*place) == code


def test_every_district_is_bundled() -> None:
    assert len(_load_districts()) == 206


def test_a_sliver_between_districts_goes_to_the_nearest_one(monkeypatch) -> None:
    from custom_components.oig_cloud.api import chmu_districts

    square = [(14.0, 50.0), (14.1, 50.0), (14.1, 50.1), (14.0, 50.1), (14.0, 50.0)]
    monkeypatch.setattr(chmu_districts, "_load_districts", lambda: {"2109": [square]})

    assert chmu_districts.find_district.__wrapped__(50.05, 14.105) == "2109"
    assert chmu_districts.find_district.__wrapped__(50.05, 14.200) is None


def _alert(*codes: str, **area) -> dict:
    return {
        "language": "cs",
        "event": "Velmi silný vítr",
        "onset": "2027-01-01T20:00:00+01:00",
        "areas": [
            {
                "polygon": None,
                "circle": None,
                "geocodes": [{"name": "CISORP", "value": c} for c in codes]
                + [{"name": "EMMA_ID", "value": f"CZ0{c}"} for c in codes],
                **area,
            }
        ],
    }


def _local(alerts, district, elevation=None):
    api = ChmuApi()
    return api._narrow_to_district(
        *api._filter_by_location(alerts, *KLADNO), district, elevation
    )


def test_a_warning_for_other_districts_is_not_local() -> None:
    here, elsewhere = _alert("2101", "2109"), _alert("2120", "7102")

    local, method = _local([here, elsewhere], "2109")

    assert local == [here]
    assert method == "district_match"


def test_an_unknown_district_cannot_rule_a_warning_out() -> None:
    alert = _alert("7102")

    assert _local([alert], None) == ([alert], "geocode_fallback")


@pytest.mark.parametrize(
    ("elevation", "area", "applies"),
    [
        (362, {"altitude_m": 700.0, "ceiling_m": None}, False),
        (900, {"altitude_m": 700.0, "ceiling_m": None}, True),
        (900, {"altitude_m": 0.0, "ceiling_m": 600.0}, False),
        (0, {"altitude_m": 700.0, "ceiling_m": None}, True),  # never set in HA
        (None, {"altitude_m": 700.0, "ceiling_m": None}, True),
    ],
)
def test_a_mountain_warning_does_not_reach_the_valley(elevation, area, applies) -> None:
    alert = _alert("2109", **area)

    local, _ = _local([alert], "2109", elevation)

    assert bool(local) is applies


def test_altitude_is_read_in_feet() -> None:
    xml = """<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><info>
      <language>cs</language><event>Silné sněžení</event><severity>Severe</severity>
      <area><areaDesc>x</areaDesc><altitude>2297</altitude></area></info></alert>"""

    area = ChmuApi()._parse_cap_xml(xml)[0]["areas"][0]

    assert area["altitude_m"] == pytest.approx(700, abs=1)
    assert area["ceiling_m"] is None


def test_the_same_event_for_another_district_is_kept() -> None:
    here, elsewhere = _alert("2109"), _alert("7102")

    assert ChmuApi()._prefer_czech_language([elsewhere, here]) == [elsewhere, here]
    assert ChmuApi()._prefer_czech_language([here, dict(here)]) == [here]
