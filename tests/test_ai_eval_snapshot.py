"""The compact situation snapshot the AI advisor reasons over.

The old prompt saw eight 15-minute rows and nothing else, and its "SoC %"
column carried kWh. These tests pin the snapshot that replaces it: real
numbers, precomputed windows, and only data the owner opted into.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from custom_components.oig_cloud.ai_eval import snapshot as snap

NOW = datetime(2026, 11, 5, 14, 5)
CAP = 15.36


def _iv(t: datetime, mode: str, price: float, soc_kwh: float, **kw):
    row = {
        "time": t.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode_name": mode,
        "spot_price": price,
        "export_price_czk": round(price / 2, 2),
        "battery_soc": soc_kwh,
        "solar_kwh": kw.pop("solar", 0.0),
        "load_kwh": kw.pop("load", 0.25),
        "grid_charge_kwh": kw.pop("charge", 0.0),
    }
    row.update(kw)
    return row


def _timeline():
    rows = []
    start = datetime(2026, 11, 5, 13, 45)  # one past interval, must be dropped
    for i in range(4 * 36):
        t = start + timedelta(minutes=15 * i)
        h = t.hour
        tomorrow = t.date() == NOW.date() + timedelta(days=1)
        # tomorrow 11-14 is the cheapest stretch, 17-20 the most expensive
        if tomorrow and 11 <= h < 14:
            price = 0.8
        elif 17 <= h < 20:
            price = 13.0
        else:
            price = 9.0
        mode = "HOME UPS" if (tomorrow and 1 <= h < 4) else "HOME I"
        charge = 0.7 if mode == "HOME UPS" else 0.0
        extra = {}
        if mode == "HOME UPS":
            extra = {
                "decision_metrics": {"home1_extra_cost_czk": 0.5},
                "decision_reason": "Nabíjení ze sítě, později bude elektřina dražší",
            }
        soc = 6.0 if (t.date() == NOW.date() and h == 23) else 12.0
        solar = 1.0 if (tomorrow and 10 <= h < 15) else 0.0
        rows.append(_iv(t, mode, price, soc, charge=charge, solar=solar, **extra))
    return rows


def _inputs(**over):
    base = {
        "now": NOW,
        "timeline": _timeline(),
        "capacity_kwh": CAP,
        "soc_pct": 83.0,
        "mode": "Home 1",
        "buy_price": 9.1,
        "sell_price": 4.2,
        "tariff": {
            "current": "NT",
            "nt_intervals": ["05.11 13:00-15:00", "05.11 20:00-24:00", "06.11 00:00-06:00"],
            "vt_intervals": ["05.11 15:00-20:00", "06.11 06:00-09:00"],
        },
        "solar": {
            "daily": {"2026-11-05": 7.7, "2026-11-06": 18.2, "2026-11-07": 4.7},
            "today_hourly": {"2026-11-05T14:00:00": 2.2, "2026-11-05T15:00:00": 1.6,
                             "2026-11-05T16:00:00": 0.8},
            "tomorrow_hourly": {"2026-11-06T11:00:00": 2.3, "2026-11-06T12:00:00": 2.9,
                                "2026-11-06T13:00:00": 2.5},
            "age_hours": 2.2,
            "stale": False,
        },
        "planned_consumption": {"today": 11.2, "tomorrow": 18.9, "profile": "Home office"},
        "boiler": {"upper_temp": 39.8, "lower_temp": 19.5, "energy_needed_kwh": 7.06,
                   "recommended_source": "FVE", "current_source": "Síť",
                   "comfort_satisfied": "no",
                   "recommended_window": {"start": "2026-11-05T14:00:00+01:00",
                                          "end": "2026-11-05T14:15:00+01:00",
                                          "spot_price": 7.35}},
        "chmu": [
            {"event": "Žádná výstraha před větrem", "severity": "Minor",
             "onset": "2026-11-04T10:10:50+01:00", "expires": "", "description": ""},
            {"event": "Silné bouřky", "severity": "Moderate",
             "onset": "2026-11-05T16:00:00+01:00", "expires": "2026-11-05T22:00:00+01:00",
             "description": "Ojedinělé silné bouřky s nárazy větru až 25 m/s."},
        ],
        "cost_today": {"plan": 100.5, "actual": 111.0, "eod": 121.0},
        "extra": [
            {"name": "Venkovní teplota 2206237016", "state": "7.5", "unit": "°C"},
        ],
        "anomalies": [
            {"at": "09:52", "kind": "bypass", "detail": "bypass ON"},
            {"at": "12:12", "kind": "nerovnovaha", "detail": "x"},
            {"at": "12:40", "kind": "nerovnovaha", "detail": "y"},
        ],
    }
    base.update(over)
    return base


def test_now_block_reports_soc_in_percent_and_kwh():
    s = snap.build_snapshot(_inputs())
    assert s["ted"]["soc_pct"] == 83
    assert s["ted"]["soc_kwh"] == 12.7
    assert s["ted"]["nakup_kc"] == 9.1
    assert s["ted"]["prodej_kc"] == 4.2
    assert s["ted"]["tarif"] == "NT"


def test_timeline_soc_kwh_is_converted_to_percent():
    # Regression: the old block printed battery_soc (kWh) under "SoC %".
    s = snap.build_snapshot(_inputs())
    assert s["soc_min"]["pct"] == round(6.0 / CAP * 100)
    assert s["soc_min"]["kdy"] == "dnes 23:00"
    for row in s["hodiny"]:
        assert 0 <= row["soc_pct"] <= 100


def test_past_intervals_are_dropped():
    s = snap.build_snapshot(_inputs())
    assert s["hodiny"][0]["h"] == "dnes 14"
    assert s["plan_bloky"][0]["od"] == "dnes 14:00"


def test_plan_blocks_group_modes_with_charge_cost_and_reason():
    s = snap.build_snapshot(_inputs())
    ups = [b for b in s["plan_bloky"] if b["rezim"] == "HOME UPS"]
    assert len(ups) == 1
    b = ups[0]
    assert b["od"] == "zítra 01:00"
    assert b["do"] == "zítra 04:00"
    assert b["ze_site_kwh"] == 8.4          # 12 slots x 0.7
    assert b["home1_priplatek_kc"] == 6.0   # 12 slots x 0.5
    assert b["cena_kc"] == "9.00"
    assert "dražší" in b["duvod"]


def test_hourly_rows_carry_prices_solar_tariff_and_mode():
    s = snap.build_snapshot(_inputs())
    rows = {r["h"]: r for r in s["hodiny"]}
    assert rows["zítra 12"]["nakup"] == 0.8
    assert rows["zítra 12"]["fve_kwh"] == 4.0
    assert rows["zítra 02"]["rezim"] == "UPS"
    assert rows["dnes 15"]["tarif"] == "VT"
    assert rows["dnes 21"]["tarif"] == "NT"


def test_cheapest_and_most_expensive_windows_are_precomputed():
    s = snap.build_snapshot(_inputs())
    w = s["okna"]
    assert w["nejlevnejsi_zitra"]["od"] == "11:00"
    assert w["nejlevnejsi_zitra"]["do"] == "14:00"
    assert w["nejlevnejsi_zitra"]["prumer_kc"] == 0.8
    assert w["nejdrazsi_dnes"]["od"] == "17:00"
    assert w["nejdrazsi_dnes"]["prumer_kc"] == 13.0


def test_solar_summary_includes_remaining_today_tomorrow_and_peak():
    s = snap.build_snapshot(_inputs())
    f = s["fve"]
    assert f["dnes_kwh"] == 7.7
    assert f["dnes_zbyva_kwh"] == 4.6
    assert f["zitra_kwh"] == 18.2
    assert f["pozitri_kwh"] == 4.7
    assert f["zitra_spicka"] == "12:00"


def test_chmu_keeps_only_real_warnings():
    s = snap.build_snapshot(_inputs())
    assert len(s["chmu"]) == 1
    w = s["chmu"][0]
    assert w["udalost"] == "Silné bouřky"
    assert w["od"] == "dnes 16:00"
    assert w["do"] == "dnes 22:00"


def test_extra_sensors_are_bounded_and_stripped_of_ids():
    extra = [{"name": f"Senzor {i}", "state": "1", "unit": ""} for i in range(25)]
    s = snap.build_snapshot(_inputs(extra=extra))
    assert len(s["senzory"]) == snap.MAX_EXTRA_ENTITIES
    s2 = snap.build_snapshot(_inputs())
    assert "2206237016" not in s2["senzory"][0]["nazev"]


def test_anomalies_are_summarised_by_kind():
    s = snap.build_snapshot(_inputs())
    kinds = {a["druh"]: a for a in s["anomalie"]}
    assert kinds["nerovnovaha"]["pocet"] == 2
    assert kinds["nerovnovaha"]["naposledy"] == "12:40"
    assert kinds["bypass"]["pocet"] == 1


def test_missing_sources_degrade_without_crashing():
    s = snap.build_snapshot({"now": NOW, "timeline": []})
    assert s["plan_bloky"] == []
    assert s["hodiny"] == []
    assert s["chmu"] == []
    text = snap.render_snapshot(s)
    assert "nedostupn" in text


def test_render_is_compact_and_readable():
    text = snap.render_snapshot(snap.build_snapshot(_inputs()))
    assert len(text) < 6000
    assert "Silné bouřky" in text
    assert "zítra 01:00–04:00" in text
    assert "2206237016" not in text


def test_fingerprint_changes_on_new_warning_but_not_on_price_noise():
    a = snap.fingerprint(snap.build_snapshot(_inputs()))
    tl = _timeline()
    tl[5]["spot_price"] += 0.3
    b = snap.fingerprint(snap.build_snapshot(_inputs(timeline=tl)))
    assert a == b
    c = snap.fingerprint(snap.build_snapshot(_inputs(chmu=[])))
    assert a != c


def test_hourly_rows_show_energy_exported_to_grid():
    # The surplus that leaves at the sell price is what a boiler or a washing
    # machine can use almost for free; the model must see when it happens.
    tl = _timeline()
    for row in tl:
        if row["time"].startswith("2026-11-06T14"):
            row["grid_export"] = 0.5
    rows = {r["h"]: r for r in snap.build_snapshot(_inputs(timeline=tl))["hodiny"]}
    assert rows["zítra 14"]["export_kwh"] == 2.0
    assert rows["zítra 13"]["export_kwh"] == 0.0
    text = snap.render_snapshot(snap.build_snapshot(_inputs(timeline=tl)))
    assert "export do sítě kWh" in text


def test_lookback_keeps_the_last_hour_of_plan_for_anomaly_runs():
    # An anomaly at 14:02 is judged against the 14:00 block; without lookback
    # that block is already gone and planned grid charging looks like a fault.
    s = snap.build_snapshot(_inputs(lookback_minutes=60))
    assert s["plan_bloky"][0]["od"] == "dnes 13:45"
    assert s["hodiny"][0]["h"] == "dnes 13"


def test_planned_charge_at_finds_the_ups_slot_with_grid_charging():
    tl = _timeline()
    hit = snap.planned_charge_at(tl, datetime(2026, 11, 6, 2, 7))
    assert hit == {"rezim": "HOME UPS", "ze_site_kwh": 0.7, "od": "02:00"}
    assert snap.planned_charge_at(tl, datetime(2026, 11, 5, 18, 0)) is None   # HOME I
    assert snap.planned_charge_at(tl, datetime(2026, 11, 9, 2, 0)) is None    # outside plan
    assert snap.planned_charge_at([], datetime(2026, 11, 6, 2, 7)) is None


def test_planned_charging_entries_are_not_counted_as_anomalies():
    entries = [
        {"at": "14:02", "kind": "grid_skok", "detail": "sit +3700W [plánované nabíjení: HOME UPS od 14:00, 0.65 kWh ze sítě]"},
        {"at": "19:10", "kind": "grid_skok", "detail": "sit +2000W"},
    ]
    s = snap.build_snapshot(_inputs(anomalies=entries))
    assert s["anomalie"] == [{"druh": "grid_skok", "pocet": 1, "naposledy": "19:10"}]


def test_flexible_load_window_prices_exported_surplus_at_the_sell_price():
    # Live advice told the owner to avoid big loads at noon while solar was
    # being exported for 4.9 Kč. The cheapest time for a washing machine or
    # the boiler is computed here: an hour with export costs the sell price.
    tl = _timeline()
    for row in tl:
        if row["time"].startswith("2026-11-06T1") and row["spot_price"] == 0.8:
            row["spot_price"], row["export_price_czk"] = 9.0, 4.5   # no cheap noon
        if row["time"].startswith(("2026-11-06T14", "2026-11-06T15", "2026-11-06T16")):
            row["grid_export"] = 0.5   # surplus leaves at the 4.5 Kč sell price
    s = snap.build_snapshot(_inputs(timeline=tl))
    flex = s["okna_flex"]["zitra"]
    assert flex["od"] == "14:00" and flex["do"] == "17:00"
    assert flex["zdroj"] == "přebytek FVE"
    assert flex["cena_kc"] == 4.5          # the sell price, not the 9 Kč buy price
    text = snap.render_snapshot(s)
    assert "PRAČKA, MYČKA, BOJLER" in text


def test_flexible_window_without_surplus_falls_back_to_buy_price():
    s = snap.build_snapshot(_inputs())
    flex = s["okna_flex"]["zitra"]
    assert flex["od"] == "11:00"
    assert flex["zdroj"] == "síť"
    assert flex["cena_kc"] == 0.8


def _small_timeline():
    rows = []
    for i in range(16):
        t = datetime(2026, 11, 5, 14, 0) + timedelta(minutes=15 * i)
        ups = i < 4
        rows.append(_iv(t, "HOME UPS" if ups else "HOME I", -0.5 if t.hour == 16 else 9.0 + i / 100,
                        6.0 + i / 4, charge=0.7 if ups else 0.0, solar=0.5 if i >= 8 else 0.0,
                        grid_export=0.2 if i >= 8 else 0.0,
                        decision_metrics={"home1_extra_cost_czk": 0.5} if ups else None,
                        decision_reason="Levná elektřina" if ups else ""))
    return rows


EXPECTED_TEXT = [
    "TEĎ: cas=05.11. 14:05, soc_pct=83, soc_kwh=12.7, kapacita_kwh=15.4, rezim=Home 1, nakup_kc=9.1,"
    " prodej_kc=4.2, tarif=NT",
    "PLÁN REŽIMŮ (od–do, režim, nabití ze sítě kWh, nákupní cena Kč/kWh, příplatek UPS proti Home 1 "
    "Kč, SoC na konci %, důvod):",
    "  dnes 14:00–15:00 HOME UPS 2.8 kWh 9.00–9.03 Kč +2 Kč SoC 44 % Levná elektřina",
    "  dnes 15:00–18:00 HOME I 0 kWh -0.50–9.15 Kč +0 Kč SoC 63 %",
    "NEJNIŽŠÍ SoC V PLÁNU: 39 % (6 kWh) dnes 14:00",
    "HODINY (hodina, nákup Kč, prodej Kč, FVE kWh, spotřeba kWh, nabití ze sítě kWh, export do sítě "
    "kWh, SoC %, režim, tarif):",
    "  dnes 14 9.02 4.5 0 1 2.8 0 44 UPS NT",
    "  dnes 15 9.05 4.53 0 1 0 0 50 H1 VT",
    "  dnes 16 -0.5 -0.25 2 1 0 0.8 57 H1 VT",
    "  dnes 17 9.13 4.57 2 1 0 0.8 63 H1 VT",
    "CENOVÁ OKNA (3 h, průměr nákupní ceny): nejlevnejsi dnes 14:00–17:00 5.86 Kč (FVE 2 kWh); nejdr"
    "azsi dnes 15:00–18:00 5.89 Kč (FVE 4 kWh)",
    "NEJLEVNĚJŠÍ ČAS PRO PRAČKA, MYČKA, BOJLER (3 h; v hodinách s exportem stojí energie jen výkupní"
    " cenu): dnes 15:00–18:00 4.46 Kč (přebytek FVE)",
    "ZÁPORNÉ CENY: dnes 16",
    "FVE PŘEDPOVĚĎ: dnes_kwh=7.7, dnes_zbyva_kwh=4.6, zitra_kwh=18.2, pozitri_kwh=4.7, zitra_spicka="
    "12:00, stari_h=2.2, zastarala=False",
    "SPOTŘEBA PLÁN: dnes_kwh=11.2, zitra_kwh=18.9, profil=Home office",
    "BOJLER: horni_c=39.8, dolni_c=19.5, potrebuje_kwh=7.1, doporuceny_zdroj=FVE, aktualni_zdroj=Síť"
    ", komfort_splnen=no, doporucene_okno=dnes 14:00–14:15, cena_okna_kc=7.35",
    "NÁKLADY DNES: plan_kc=100.5, zatim_kc=111, odhad_konec_dne_kc=121",
    "VÝSTRAHY ČHMÚ:",
    "  Silné bouřky (Moderate) dnes 16:00 až dnes 22:00. Ojedinělé silné bouřky s nárazy větru až 25"
    " m/s.",
    "DALŠÍ SENZORY (vybral majitel): Venku=7.5 °C {\"humidity\": 80}; Wallbox=stojí",
    "ANOMÁLIE ZA 23 H (druh×počet, naposledy): bypass×1 09:52, nerovnovaha×2 12:40",
]


def test_rendered_text_is_exactly_this():
    """The whole text the model reads, every section present."""
    extra = [{"name": "Venku", "state": "7.5", "unit": "°C", "details": {"humidity": 80}},
             {"name": "Wallbox", "state": "stojí"}]
    text = snap.render_snapshot(snap.build_snapshot(_inputs(timeline=_small_timeline(), extra=extra)))
    assert text.split("\n") == EXPECTED_TEXT


def test_rendered_text_without_any_source_is_exactly_this():
    assert snap.render_snapshot({}) == "PLÁN REŽIMŮ: (nedostupný)\nVÝSTRAHY ČHMÚ: žádné"
