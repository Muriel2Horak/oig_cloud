# Změna serveru pro anonymní data o energii (ke schválení)

Týká se `docker-vm` (stack `/srv/control-stack/oig-telemetry`) a O2 modemu. Stav serveru ověřen 1. 1. 2027.

Dokud se změna neprovede, volba `share_energy_data` nic neodešle: integrace posílá tato data jen šifrovaně na port 8883 a ten server nemá otevřený.

## 0. Současný stav přístupu

Od 29. 12. 2026 platí na brokeru pravidla přístupu (`acl_file /mosquitto/data/acl`, `password_file /mosquitto/config/passwd`):

- Klient bez přihlášení smí jen posílat, a to do `oig/telemetry/#`, `oig/cloud-telemetry/#` a `oig/events/#`.
- Číst telemetrii smí jen přihlášený sběrač (telegraf).

Ověřeno zvenku: anonymní odběr broker přijme, ale žádnou zprávu nedoručí, i když zprávy v tu chvíli chodí. Dřívější nález v tomto dokumentu, že telemetrii může číst kdokoli, tím přestal platit.

Soubor `mosquitto/acl.txt` ve stacku broker nepoužívá. Platná pravidla jsou ve svazku `mosquitto_data`.

## 1. Pravidla přístupu (`/mosquitto/data/acl` v kontejneru)

```diff
 topic write oig/telemetry/#
 topic write oig/cloud-telemetry/#
 topic write oig/events/#
+topic write oig/energy/#

 user <sběrač>
 topic read oig/telemetry/#
 topic read oig/cloud-telemetry/#
+topic read oig/energy/#
```

## 2. `mosquitto/mosquitto.conf`

```diff
 listener 1883
 allow_anonymous true
+
+listener 8883
+allow_anonymous true
+certfile /mosquitto/certs/fullchain.pem
+keyfile /mosquitto/certs/privkey.pem
```

`acl_file` a `password_file` už v konfiguraci jsou a platí pro všechny porty.

## 3. `docker-compose.yml` (služba `mosquitto`)

```diff
     ports:
       - "1883:1883"
+      - "8883:8883"
       - "9001:9001"
     volumes:
       - ./mosquitto/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro
       - ./mosquitto/passwd:/mosquitto/config/passwd
+      - /srv/control-stack/oig-edge/certs/fullchain.pem:/mosquitto/certs/fullchain.pem:ro
+      - /srv/control-stack/oig-edge/certs/privkey.pem:/mosquitto/certs/privkey.pem:ro
```

Po obnově certifikátu (acme.sh) je potřeba mosquitto restartovat. Do `renewal-hooks` patří `docker restart ctrl-mosquitto`.

## 4. Telegraf (`telegraf/telegraf.conf`)

```toml
[[inputs.mqtt_consumer]]
  name_override = "energy_slots"
  servers = ["tcp://mosquitto:1883"]
  topics = ["oig/energy/#"]
  username = "${MQTT_USERNAME}"
  password = "${MQTT_PASSWORD}"
  data_format = "json_v2"
  [[inputs.mqtt_consumer.json_v2]]
    measurement_name = "energy_slots"
    [[inputs.mqtt_consumer.json_v2.tag]]
      path = "install_id"
    [[inputs.mqtt_consumer.json_v2.object]]
      path = "slots"
      timestamp_key = "t"
      timestamp_format = "unix"
      disable_prepend_keys = true

[[inputs.mqtt_consumer]]
  name_override = "energy_box"
  servers = ["tcp://mosquitto:1883"]
  topics = ["oig/energy/#"]
  username = "${MQTT_USERNAME}"
  password = "${MQTT_PASSWORD}"
  data_format = "json_v2"
  [[inputs.mqtt_consumer.json_v2]]
    measurement_name = "energy_box"
    timestamp_path = "sent_at"
    timestamp_format = "unix"
    [[inputs.mqtt_consumer.json_v2.tag]]
      path = "install_id"
    [[inputs.mqtt_consumer.json_v2.field]]
      path = "box.capacity_kwh"
    [[inputs.mqtt_consumer.json_v2.field]]
      path = "box.bat_min_pct"
    [[inputs.mqtt_consumer.json_v2.field]]
      path = "box.charge_kw"
    [[inputs.mqtt_consumer.json_v2.field]]
      path = "integration_version"
      type = "string"

[[outputs.influxdb_v2]]
  # urls, token and organization as in the existing outputs
  bucket = "energy"
  namepass = ["energy_slots", "energy_box"]
```

Do stávajícího výstupu `bucket = "telemetry"` doplnit `namedrop = ["energy_slots", "energy_box"]`, aby se data neukládala dvakrát.

## 5. InfluxDB

Nový bucket `energy` s retencí 365 dní:

```bash
docker exec ctrl-influxdb influx bucket create --name energy --retention 365d --org <org>
```

## 6. O2 modem

Forward TCP 8883 na 10.0.0.161:8883, stejně jako dnes 1883.

## Pořadí a návrat

1. Bucket, telegraf a doplněná pravidla přístupu. Ověřit, že telemetrie integrace i proxy dál chodí (`telemetry_top` a `cloud_telemetry_events` přibývají) a že anonymní odběr nedostane ani `oig/energy/#`.
2. Listener 8883 a port forward.
3. Návrat: záloha `mosquitto.conf`, `/mosquitto/data/acl`, `docker-compose.yml` a `telegraf.conf` s příponou `.bak-energy-<datum>`, pak `docker compose up -d`.
