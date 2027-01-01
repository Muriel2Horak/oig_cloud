# OIG Cloud pro Home Assistant — poznámky k vydání 2.4.13

Verze 2.4.13 umí nabít baterii do plna před výstrahou ČHMÚ, která může přinést výpadek elektřiny, a opravuje výběr místních výstrah.

---

## 🔋 **Plná baterie před výstrahou ČHMÚ**

V nastavení baterie je nová volba **Plná baterie před výstrahou ČHMÚ**. Ve výchozím stavu je vypnutá.
Po zapnutí plánovač nabije baterii na 100 % v nejlevnějších hodinách, které do výstrahy zbývají, a od dvou
hodin před jejím začátkem do jejího konce z baterie nebere. Dům mezitím odebírá ze sítě a ze slunce.

Počítá se vítr, bouřky, ledovka, námraza a silné sněžení. Zvolit můžete, jestli má baterie reagovat jen na
oranžové a červené výstrahy, nebo i na žluté, u kterých ČHMÚ samo zmiňuje energetiku nebo elektřinu.

Funkce potřebuje zapnutý modul Výstrahy ČHMÚ, předpověď baterie a automatické přepínání režimů.
Držení plné baterie něco stojí: dům po dobu výstrahy kupuje proud ze sítě i v drahých hodinách.

## 📍 **Místní výstrahy jsou opravdu místní**

Integrace dosud ukazovala jako místní každou výstrahu v republice. Nově vybírá jen ty, které ČHMÚ vydalo
pro obec s rozšířenou působností, ve které dům leží, a pro jeho nadmořskou výšku. Senzor místní výstrahy
proto po aktualizaci nejspíš ukáže nižší stupeň než dřív.

Hranice obcí jsou součástí integrace (ČÚZK, RÚIAN, CC BY 4.0) a poloha domu se nikam neposílá.
