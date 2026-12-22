# HA-Annahmen

<!-- Vorlage aus repo-vorlagen/vorlagen/ha-annahmen.md. Der HA-Beta-Bericht (repo-vorlagen/ha-beta-bericht.md)
     gleicht diese Liste jeden Monat mit den Neuerungen der HA-Beta ab. Nur festhalten, was bei einer Änderung in HA
     still kaputtginge. -->

Worauf sich dieses Repo bei Home Assistant verlässt. Bei jeder Änderung am Code mitpflegen.

**Getestet mit:** HA 2026.9.3 (Test-venv), zuletzt lokal gegen HA 2026.12.0 (03.12.2026), CI-Frühwarnung gegen die neueste HA · **Mindestversion:** 2026.9.0 (`hacs.json`)

## Annahmen

| Annahme | Wo im Code | Abgesichert durch |
|---|---|---|
| HAs Bleak-Wrapper (`BleakClientWithServiceCache` aus bleak_retry_connector, zur Laufzeit von HA ersetzt) wählt den Proxy in der **privaten** Methode `_async_get_best_available_backend_and_device(manager)` und hat `_async_get_backend_for_ble_device(manager, scanner, device)`. Fehlt sie, gibt es eine Warnung und die automatische Wahl. | `ble.py` `_client_class` | `tests/test_proxy.py` `test_preferred_first_then_automatic`, `test_missing_private_api_warns_once` |
| Der verbundene Client hat das private Attribut `_connected_scanner` mit `name` und `source` (Proxy der laufenden Verbindung); sonst Rückfall auf `device.details["source"]` + `async_scanner_by_source`. | `ble.py` `_source_name`, `_source_id` | `tests/test_proxy.py` `test_source_name_and_id_fallbacks` |
| `bluetooth.async_current_scanners` liefert Scanner mit `source`, `name`, `connectable`; `async_scanner_devices_by_address(..., connectable=True)` liefert Treffer mit `scanner` und `advertisement.rssi`. | `config_flow.py` `_proxy_options`, `ble.py` | `tests/test_proxy.py` `test_options_list_proxies` |
| `service.async_register_platform_entity_service` (Dienste an der Licht-Plattform, auch mit `SupportsResponse.ONLY`). | `__init__.py` `async_setup` | `tests/test_integration.py` (`test_get_programs`, `test_set_pro_program`, …) |
| `async_get_translations(hass, lang, "selector", {DOMAIN})` liefert Schlüssel der Form `component.<domain>.selector.<key>.options.<option>` (Proxy-Beschriftungen, Grundname neuer Profile). | `config_flow.py` `_proxy_options`, `coordinator.py` `async_save_profile` | `tests/test_proxy.py` `test_options_labels_english`, `tests/test_profiles.py` `test_save_and_apply` („Profil 1“) |
| `OptionsFlowWithReload` lädt den Eintrag nur nach dem Options-Dialog neu; `async_update_entry(options=…)` von außen (Knopf „Programm als Profil speichern“) lädt **nicht** neu, die Verbindung bleibt. | `config_flow.py`, `coordinator.py` `async_save_profile` | `tests/test_profiles.py` `test_save_and_apply` (gleicher Coordinator, keine neue Verbindung) |
| Options-Menü per `async_show_menu(menu_options=[…])`: HA springt selbst in `async_step_<option>`; ohne Profile öffnet der Dialog direkt den Schritt `settings`. | `config_flow.py` `FluvalOptionsFlow` | `tests/test_profiles.py` `test_options_*`, `tests/test_config_flow.py` `test_options` |
| `SelectEntity.options` ist in HA eine `cached_property`; `FluvalProfile` überschreibt sie mit einer normalen `property`, damit neue Profile ohne Neuladen in der Auswahl erscheinen. | `select.py` `FluvalProfile` | `tests/test_profiles.py` `test_save_and_apply` (Optionen der Auswahl nach dem Knopf ohne Neuladen) |
| Dieselbe Überschreibung als normale `property` nutzen `FluvalPreset` und `FluvalEffect` (`options`) sowie `FluvalLight` (`supported_color_modes`, `effect_list`), weil die Werte vom Modell bzw. von den gespeicherten Presets abhängen. | `select.py`, `light.py` | `tests/test_aquasky3.py` |
| `ColorMode.RGBW` mit `rgbw_color` als 0–255-Tupel (AquaSky 3.0); die fünfkanaligen Modelle bleiben bei `ColorMode.RGB`. | `light.py` `rgbw_color`, `async_turn_on` | `tests/test_aquasky3.py` |
| `light.turn_on` prüft `effect` **nicht** gegen `effect_list` (nur `cv.string`); das Licht lehnt unbekannte Namen darum selbst mit `unknown_effect` ab, statt still zur Mischung zurückzukehren. Prüft HA künftig selbst, bleibt das harmlos. | `light.py` `async_turn_on` | `tests/test_integration.py` `test_unknown_effect_is_rejected` |
| Discovery über `service_uuid` im Manifest; `BluetoothServiceInfoBleak.service_uuids`/`service_data` enthalten den FACEBD-Dienst, wenn die Produkt-ID fehlt. | `manifest.json`, `products.py` `has_facebd_service`, `config_flow.py` `detect` | `tests/test_aquasky3.py` |
| Zustände über 255 Zeichen schreibt HA nicht (Fehler im Log, Zustand „unknown“) → Profilnamen höchstens 100 Zeichen. | `const.py` `PROFILE_NAME_MAX`, `config_flow.py`, `profiles.py` | `tests/test_profiles.py` `test_options_name_length` |
| `ConfigEntry.async_create_task` wird beim Entladen **abgewartet** (bis 10 s), `async_create_background_task` dagegen **abgebrochen**. Abfragen/Trennen aus Rückrufen laufen deshalb als Eintrags-Task: abbrechen mitten im Verbindungsaufbau hinterließe eine verwaiste Proxy-Verbindung. | `coordinator.py` `_reconnect`, `_on_advertisement`, `_touch_idle` | `tests/test_integration.py` `test_unload_waits_for_refresh_started_by_advertisement` |
| `import voluptuous as vol` für Dienst- und Formular-Schemas. Seit HA 2026.12 prüft HA mit probatio und leitet `voluptuous` beim Start darauf um (`install_as_voluptuous` in `homeassistant/__init__.py`); zur Laufzeit gleich, nur mypy gegen 2026.12 meldet Typfehler (`probatio.Schema` erwartet). Umstieg auf `import probatio` erst, wenn die Mindestversion ≥ 2026.12 ist. Fällt die Umleitung weg, brechen Optionen und Dienste. | `__init__.py`, `config_flow.py` | `tests/test_config_flow.py`, `tests/test_integration.py` (CI-Frühwarnung gegen die neueste HA) |
| Fehlermeldungen von Diensten zeigt das Frontend über `translation_key` + `translation_placeholders` in der Sprache des Nutzers (`str()` der Ausnahme ist immer Englisch). Abgelehnte Programme tragen darum je Grund einen eigenen Schlüssel (`ProtocolError.reason`) statt eines englischen `{error}`. Verbleibende Details in `{error}`/`{state}` (Verbindungsfehler, `not_confirmed`, Reparaturhinweis, Attribut `last_error`) sind englisch, nie deutsch. | `protocol.py` `ProtocolError`, `coordinator.py` `_input_error` | `tests/test_integration.py` `test_program_errors_have_own_translation_keys`, `test_every_protocol_error_reason_is_translated`, `test_error_details_are_english` |
| Dienst-`target` in `services.yaml` erlaubt nur Entity-Filter (`integration`, `domain`, `device_class`, `supported_features`); hassfest lehnt Geräte-Filter (z. B. `model`) ab. AquaSky-only-Dienste (`set_auto_program`, `save_preset`) lassen sich im Dialog darum nicht auf das Modell eingrenzen und prüfen das Modell selbst. | `services.yaml`, `coordinator.py` `async_set_auto_program`, `async_save_preset` | hassfest (CI), `tests/test_aquasky3.py` `test_reef_keeps_existing_entities_and_gates_aquasky_features` |
| Entity-Registry `async_get_entity_id("light", DOMAIN, unique_id)` für das Präfix neuer Entity-IDs. | `__init__.py` `_object_prefix` | `tests/test_integration.py` (Fixture `registered`) |
| `_unrecorded_attributes` einer Entität hält Attribute aus der Recorder-Datenbank heraus, im Zustand bleiben sie | `binary_sensor.py` | `tests/test_integration.py::test_last_contact_is_not_recorded` |
| Eine Szene und eine Aktion mit mehreren Entitäten als Ziel rufen die Entitäten gleichzeitig auf (`PARALLEL_UPDATES = 0`), nicht nacheinander. Regler, die nur gemeinsam gesendet werden können, werden darum zu einem Befehl gesammelt (`asyncio.sleep(0)`). | `coordinator.py` `async_set_channel` | `tests/test_integration.py` `test_scene_sets_all_channels` |
| `async_remove_entry` läuft beim Entfernen eines Eintrags nach dem Entladen, auch wenn er nie geladen war; HA räumt selbst weder eigene `Store`-Dateien noch Reparaturhinweise weg. Der Eintrag ist dabei schon aus `async_get_entry` verschwunden; laufende Verbindungsversuche laufen weiter (HA wartet höchstens 10 s) und dürfen Datei und Hinweis nicht neu anlegen | `__init__.py` `async_remove_entry`, `coordinator.py` `_removed` | `test_integration.py::test_remove_entry_leaves_nothing_behind`, `::test_remove_while_connecting` |

## Fremde Integrationen

- `weather` (beliebige Wetter-Entität aus den Optionen): Zustände `lightning`, `lightning-rainy`, `partlycloudy`,
  `cloudy` (`coordinator.py` `weather_effect`).

## Prüfbefehl

Frühwarnung gegen die neueste HA läuft montags in der CI (`.github/workflows/pruefung.yml`). Lokal:

```sh
.venv/bin/python -m pytest -q -p no:logging
```
