# OIG Cloud pro Home Assistant - poznámky k vydání 2.5.0

Verze 2.5.0 plánuje vedle baterie i nabíjení elektroauta a ohřev bojleru, umí ovládat box lokálně přes
OIG Proxy a před výstrahou ČHMÚ nabije baterii do plna. AI hodnocení radí konkrétní kroky s časem
a úsporou v Kč.

Nové funkce jsou ve výchozím stavu vypnuté. Po aktualizaci se bez zásahu změní jen to, co je v části
„Co se změní hned“.

---

## 🚗 **Nabíjení elektroauta**

Na dashboardu je nová záložka **Auto**. Funguje s jakýmkoli autem a nabíječkou, které máte v Home
Assistantu. Průvodce entity najde a vy je potvrdíte.

- Z historie stavu baterie auta se plánovač naučí, kdy v který den odjíždíte. Nabíjí v nejlevnějších
  čtvrthodinách před odjezdem a hlídá, aby auto, bojler a baterie dohromady nepřetížily hlavní jistič.
- Kalendář zná české svátky, dovolenou i jednotlivé cesty. Tlačítka **Nabít ihned** a **Nabít do**
  platí pro jednu jízdu.
- Plánovač může spínat nabíječku, řídit její proud, nastavit v autě limit nabití a auto před odjezdem
  vytopit. Když si auto po startu topení limit samo sníží, nastaví ho znovu.
- Když auto přestane hlásit stav baterie, počítá se dál z údajů nabíječky. Po 30 minutách přijde upozornění,
  volitelně i na telefon.
- Když je nabíječka na zálohovaném výstupu boxu, auto se nabíjí jen v režimu Home UPS, aby nepřetížilo střídač.

## 🔥 **Bojler**

- Nový senzor předpovídá, kdy a kolik bude bojler topit. Plánovač s tím počítá, i když ohřev sám neřídí.
- Cirkulace teplé vody se řídí podle naučeného odběru, svátky bere jako víkend a umí se ohlížet na to,
  jestli je někdo doma.
- Entity bojleru umí integrace najít a nabídnout k potvrzení.

## ⛈️ **Plná baterie před výstrahou ČHMÚ**

Nová volba v nastavení baterie. Plánovač před výstrahou nabije baterii na 100 % v nejlevnějších hodinách,
které zbývají, a od dvou hodin před začátkem do konce výstrahy z ní nebere. Počítá se vítr, bouřky, ledovka,
námraza a silné sněžení. Vybrat můžete jen oranžové a červené výstrahy, nebo i žluté, u kterých ČHMÚ
zmiňuje energetiku nebo elektřinu.

Funkce potřebuje zapnutý modul Výstrahy ČHMÚ, předpověď baterie a automatické přepínání režimů.
Dům po dobu výstrahy kupuje proud ze sítě i v drahých hodinách, takže plná baterie něco stojí.

## 🔋 **Držení baterie (jen přes OIG Proxy)**

Plánovač umí baterii podržet na dražší hodiny i v Home 1: zvedne v boxu minimum baterie na její aktuální
stav a dům mezitím jede ze sítě. Každou změnu ověří zpětným čtením. Když se neověří, držení na hodinu
vypne a vrátí vaše minimum. Podobně umí naplánovat prodej z baterie do sítě, ten ale musí povolit
distributor. Obě volby jsou ve výchozím stavu vypnuté.

## 📊 **Data z elektroměru distributora**

V Ceny → Distribuce a DPH můžete vybrat statistiku odběru a dodávky z elektroměru distributora, například
z integrace ČEZ PND. Náklady a výnosy se pak počítají z ní. Hodiny, které ještě nedorazily, se berou
z boxu a později se přepočítají. Nové senzory ukazují, o kolik se měření boxu od elektroměru liší.

## 🤖 **AI hodnocení s konkrétními doporučeními**

Dosud se AI ozvala jen tehdy, když detektor zachytil skok odběru, a viděla dvě hodiny plánu dopředu.
Většina hlášení proto radila přepojit spotřebič na jinou fázi. Navíc dostávala stav baterie v kWh
pod nadpisem „SoC %“, takže psala nesmysly typu „SoC klesne na 15 %“ u plné baterie.

Nově dostane AI souhrn s reálnými čísly:

- bloky plánu Home 1 / Home UPS s nabíjením ze sítě, cenou a příplatkem proti Home 1,
- hodinovou tabulku nákupní a výkupní ceny, výroby, spotřeby, exportu, SoC a tarifu VT/NT,
- nejlevnější a nejdražší tříhodinová okna a nejlevnější čas pro pračku, myčku nebo bojler
  (hodina, kdy jde přebytek do sítě, se počítá výkupní cenou),
- předpověď FVE na dnešek, zítřek a pozítří, stav bojleru, skutečné výstrahy ČHMÚ a dnešní náklady proti plánu.

Odpověď má tři části: situaci, rizika a nejvýš tři kroky. Každý krok má čas, akci, důvod a odhad
úspory v Kč, například „zítra 11:00-14:00 ohřej bojler (4 kWh) ze solárního přebytku, energie stojí
jen výkupní cenu kolem 5 Kč místo 8,5-9,5 Kč“. Dlaždice AI hodnocení je zobrazí jako přehledný seznam.

AI běží v 6, 14 a 20 hodin, dále když přibude nebo zmizí výstraha ČHMÚ, když vyjdou zítřejší ceny,
když se výrazně změní předpověď výroby a při anomálii. Tlačítkem **Obnovit** v dlaždici si nové
hodnocení vyžádáte kdykoli, nejvýš jednou za 5 minut.

V Nastavení → AI přibylo pole **Další senzory pro AI**. Vyberte nejvýš 10 entit, které má AI brát
v úvahu, třeba venkovní teplotu, počasí nebo wallbox. Odchází jen název, stav a jednotka, u entity
počasí navíc teplota, oblačnost, vlhkost a vítr. ID entity ani číslo boxu se neposílá. Změna výběru
spustí nové hodnocení při nejbližším hodinovém běhu.

Funguje s poskytovatelem Groq, NVIDIA nebo AI Task z Home Assistanta, který máte nastavený v Nastavení → AI.

## 🔌 **Ovládání boxu přes OIG Proxy**

V nastavení integrace přibyla volba **Řídit přes OIG Proxy**, ve výchozím stavu vypnutá. Nabízí se
jen tomu, kdo čte data lokálně nebo v hybridním režimu. Po zapnutí jdou změny režimu, přetoků
a bojleru přes proxy přímo do boxu místo přes cloudový portál. Když integrace přejde na cloud
(proxy nedodává data), jdou zápisy přes cloud jako dřív. Vše dál hlídá shield. Lokální krok
dokončí, jakmile OIG Proxy (verze 2.1.2 a novější) nahlásí, že box nastavení potvrdil, takže nečeká
na tabulku parametrů, kterou box posílá jen občas. Když proxy nahlásí, že box nastavení nepřevzal,
nebo do 4 minut nepřijde žádný výsledek, pošle shield nastavení ještě jednou. Když neprojde ani
podruhé, zkusí to přes cloud, a kde to nejde, krok selže a fronta se uvolní. Režim boxu se navíc
bere z události, kterou box zapíše při přepnutí („HG I Start“, „HG IV-UPS Start“). HA, shield
i plánovač tak změnu vidí hned, ne až když box pošle tabulku parametrů (jednou to bylo za 15 minut).
Když box tuto událost nezapíše, platí režim, který potvrdil, jakmile box ohlásí dokončení nastavení
(„SetAsReq End“). Nabíjecí proud v Home UPS se pak nastaví, i když entita proxy ještě ukazuje
předchozí režim.

Přes proxy jdou i dvě věci, které cloud neumí:

- **Nabíjecí proud v režimu Home UPS.** Služba `set_box_mode` přijímá `charge_current` v ampérech.
  Shield nejdřív přepne do Home UPS, počká na potvrzení boxu a teprve potom zapíše proud, protože
  přepnutí do Home UPS vrací proud na 50 A. Strop je limit boxu, případně nižší strop z nastavení.
  Na boxu autora tak šlo nabíjet ze sítě až 6,4 kW místo 2,6 kW přes cloud.
  Volba **Nabíjecí proud v Home UPS přes proxy** (ve výchozím stavu 0, tedy vypnuto) nastaví
  tento proud po každém přepnutí do Home UPS, i když přepíná plánovač. Plánovač pak počítá
  s nabíjecím výkonem proud × aktuální napětí baterie místo pevně nastavených kW.
- **Prodej z baterie do sítě.** Nové služby `battery_export` a `stop_battery_export` vybíjí baterii
  do sítě s nastaveným limitem výkonu. Prodej vždy skončí: v zadaný čas, při restartu Home Assistanta
  nebo když SoC klesne na minimum. Potom se vrátí původní limit přetoků.

## 🔁 **Co se změní hned**

- **Ruční přepnutí režimu vydrží.** Plánovač ho nevrátí za pár minut, drží nejméně 15 minut a nejdéle
  do konce následující čtvrthodiny.
- **Bojler se bere jako spotřebič na nezálohovaném okruhu.** Jeho ohřev ze sítě se nepřičítá k zátěži
  baterie. Kdo ho má na zálohovaném výstupu boxu, zapne volbu v nastavení bojleru.
- Místní výstraha ČHMÚ nejspíš ukáže nižší stupeň než dřív.
- Plánovač si drží minimum baterie s malou rezervou nad hodnotou, při které box začne sám nabíjet ze sítě.

## 🔧 **Opravy**

- Integrace ukazovala jako místní každou výstrahu ČHMÚ v republice. Teď vybere jen ty, které platí pro
  obec s rozšířenou působností, ve které dům leží, a pro jeho nadmořskou výšku. Poloha se nikam neposílá.
- Auto na zálohovaném výstupu se už nepočítá do běžné spotřeby domu, takže neplete předpověď.
- Plánovač si bere minimum baterie z vašeho nastavení, když ho sám v boxu řídí. Dřív mohl svou vlastní
  dočasnou hodnotu považovat za trvalé minimum.
- Stav bypassu se při lokálním čtení bere přímo z boxu.
- Po restartu Home Assistanta ukazoval senzor režimu boxu na 5-7 sekund „Home UPS“, přestože box
  byl v Home 1. Integrace si stihla stáhnout zastaralá data z cloudu dřív, než naběhla proxy.
  V lokálním režimu teď nejdřív počká na lokální data (nejdéle po dobu nastavené ochranné lhůty startu).
- S více boxy hlídal shield při změně režimu bojleru senzor výchozího boxu, ne boxu, kterému byl
  příkaz určen.
- Skok odběru během plánovaného nabíjení v režimu Home UPS už AI nehlásí jako „velký spotřebič“
  a nabíjení baterie neplete s vybíjením.
- AI hodnocení s bezplatným Groqem mlčelo, protože dotaz přesahoval jeho limit velikosti a záložní model
  Groq mezitím vypnul. Dotaz se teď v případě potřeby zkrátí a záložní model je nový. Delší odpovědi se už neztrácejí.
- Hodinový běh AI se po startu spouštěl dvakrát naráz a poskytovatel jedno volání odmítal.
- Z řetězce modelů Groq zmizel `qwen/qwen3.6-27b`, který Groq už nenabízí (vracel 404).
- Nástroje pro sestavení dashboardu přešly na vite 7 a vitest 4 kvůli bezpečnostním opravám.
  Dashboard se dál sestavuje i pro starší webview aplikace Home Assistant.
