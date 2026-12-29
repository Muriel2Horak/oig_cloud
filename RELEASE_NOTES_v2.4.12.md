# OIG Cloud pro Home Assistant — poznámky k vydání 2.4.12

Verze 2.4.12 opravuje obnovu spojení s telemetrií po výpadku a vrací platnost volbě telemetrii vypnout.

---

## 🔁 **Spojení s telemetrií se po výpadku samo obnoví**

Od verze 2.4.1 se po přerušení spojení s telemetrickým serverem integrace už znovu nepřipojila, dokud jste
nerestartovali Home Assistant nebo integraci. Přitom si o sobě myslela, že spojení má. Příčinou byla chyba
v obsluze odpojení, která zastavila vlákno knihovny MQTT. Od verze 2.4.12 integrace pozná, že spojení
spadlo, a připojuje se znovu sama. Mezi pokusy čeká stále déle, nejvýše dvě minuty, a pokaždé trochu jinou
dobu, aby se po výpadku serveru nepřipojily všechny domácnosti ve stejnou vteřinu.

## 🔕 **Volba „bez telemetrie“ opravdu funguje**

Kdo má v nastavení integrace (options) zapnuté `no_telemetry`, tomu se integrace k telemetrickému serveru
vůbec nepřipojí a nic neodešle. Při změně volby se integrace sama načte znovu, restart Home Assistantu
není potřeba. Kdo volbu nemá, nezmění se mu nic: posílá se totéž co dosud, stále bez jména
a hesla.
