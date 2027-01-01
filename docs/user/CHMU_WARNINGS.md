# ČHMÚ meteorologická varování (volitelný modul)

OIG Cloud integrace umí volitelně načítat meteorologické výstrahy z **ČHMÚ (CAP XML)** a vystavit je jako entity v Home Assistant. Podle výstrah může UI zobrazovat indikaci a integrace může data použít i pro plánování (pokud máte zapnuté příslušné části dashboardu).

## Zapnutí modulu

- Při prvotním nastavení (wizard): zapněte volbu `🌦️ Varování ČHMÚ`.
- Dodatečně v **Options**: zapněte `enable_chmu_warnings`.

## Co se vytváří v Home Assistant

Vytvářené entity jsou ve výchozím stavu typicky **vypnuté** (disabled), protože nejde o základní funkci – po zapnutí modulu si je aktivujte v UI podle potřeby.

Typicky dostupné entity:

- `sensor.oig_<box_id>_chmu_warning_level` – lokální úroveň výstrahy (0–4)
- `sensor.oig_<box_id>_chmu_warning_level_global` – nejvyšší úroveň výstrahy v ČR (0–4)
- `binary_sensor.oig_<box_id>_chmu_warning_active` – `on` pokud lokální úroveň ≥ 2 (Moderate)

Úrovně:

- `0` – žádné varování
- `1` – Minor (bez výstrahy, jen informace)
- `2` – Moderate (žlutá)
- `3` – Severe (oranžová)
- `4` – Extreme (červená)

## Plná baterie před výstrahou

V nastavení baterie lze zapnout **Plná baterie před výstrahou ČHMÚ** (ve výchozím stavu vypnuto).
Plánovač pak nabije baterii na 100 % v nejlevnějších hodinách, které do výstrahy zbývají, a od
2 hodin před jejím začátkem do jejího konce z baterie nebere. Dům mezitím odebírá ze sítě a ze
slunce. Když už nezbývá dost času, nabíjí hned naplno.

- Počítá se vítr, bouřky, ledovka, námraza a silné sněžení. Vedra, mráz, déšť, povodně a požáry ne.
- **Od jakého stupně:** výchozí je oranžová a červená. S volbou žluté se přidají i žluté výstrahy,
  u kterých ČHMÚ samo zmiňuje energetiku nebo elektřinu.
- Potřebuje zapnutý modul Výstrahy ČHMÚ, předpověď baterie a automatické přepínání režimů.
- Výstrahy, se kterými plán počítá, jsou v atributu `outage_reserve_warnings` senzoru
  `sensor.oig_<box_id>_battery_forecast`.

## Poznámky

- Data se berou z veřejného ČHMÚ CAP feedu a jsou cacheovaná (typicky hodinová aktualizace).
- Výstraha je lokální, když ji ČHMÚ vydalo pro obec s rozšířenou působností, ve které dům leží.
  Hranice obcí (ČÚZK, RÚIAN, CC BY 4.0) jsou součástí integrace, poloha domu se nikam neposílá.
  Výstrahy jen pro určitou nadmořskou výšku se řídí výškou nastavenou v Home Assistantu.
- Lokální výstrahy vyžadují, aby integrace měla k dispozici rozumnou GPS polohu (např. z nastavení HA / Solar Forecast).
