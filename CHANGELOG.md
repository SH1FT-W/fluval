# Changelog

## Unreleased

## 26.12.8 – 22.12.2026

- **Fix:** removing a lamp left its stored state (`.storage/fluvalble.<id>`) and, if it was unreachable, its notice under
  Repairs behind. Both now go with it.

## 26.12.7 – 22.12.2026

- **Fix:** a scene (or one action with several channel sliders as target) set only the last channel, and the lamp ran
  through one command per channel. Sliders set at the same moment now go to the lamp together in one command.
- **Fix:** the diagnostics file contained the Bluetooth address of the proxy, and error texts could contain the lamp's.
  They are now replaced by "address 1", "address 2" and so on, so the file can be attached to a public issue.
- Setup says to close the Fluval app first (the lamp allows only one connection), and a refused name for a profile or a
  colour preset stays in the form, so it can be corrected instead of typed again.

## 26.12.6 – 22.12.2026

- **Fix:** switching on after switching off with a transition brought back the last barely lit step of the fade. It now brings back the mix from before.
- `fluvalble.set_channels` without any channel (for example only `transition`) is refused with a clear message. Before, it ended the running program or effect and froze the current colour.
- Diagnostics log and warnings are in English now (were German), so they read the same in every bug report.
- Smaller database: the attribute `last_contact` of the reachable sensor (new every 30 seconds) is no longer written to the recorder history. It still shows on the entity.
- **Transitions survive a restart:** if Home Assistant restarted during a long transition, for example a 60 minute sunset, the light stayed at the half dimmed step. The transition now goes on for the time left, or goes straight to its target if the time is over. If the lamp was changed in the app meanwhile and "hold state" is off, that change stays.

## 26.12.5 – 20.12.2026

- **Fix:** connection errors showed a German detail in every language, for example "The Fluval lamp did not answer:
  Zeitüberschreitung". The detail in error messages, in the Repairs notice and in the attribute `last_error` of the
  reachable sensor is English now, and "The lamp did not accept the command" names the lamp's state in English
  ("manual on 22/77/100/66/44").
- Options: the weather field is now called "Weather entity" and says that it only works together with the select
  "Effects from weather" on the device page, which starts as off. README and project page say the same.

## 26.12.4 – 20.12.2026

- **New:** French, Dutch and Spanish translations.
- Rejected programs and timed effects (for example the same time twice in `set_pro_program`, a ramp over 240 minutes
  in `set_auto_program`) now show the whole message in your language, not an English detail inside a translated
  message.

## 26.12.3 – 20.12.2026

- **Fix:** `light.turn_on` with an effect the light does not have (a typo, or an AquaSky 3.0 effect on a Reef or
  Plant light) silently ended a running effect and went back to the colour mix. It now stops with an error that lists
  the effects of the light. The names of the previous integration (e.g. "Crescent moon") still work.
- **Fix:** the detail of a rejected program (for example the same time twice in `set_pro_program`) was shown in German
  in every language. It is English now.
- Action `set_timed_effects`: the field help no longer lists only the Reef and Plant effects; any name from the
  light's effect list works, on the AquaSky 3.0 all 11.
- README: AquaSky 3.0 notes for `light.turn_on` (RGBW, 11 effects), `get_programs` and timed effects; the attribute
  `last_contact` of the reachable sensor.

## 26.12.2 – 13.12.2026

- **New:** AquaSky 3.0 LED (product 532, FACEBD service) with four RGBW channels and 11 effects. Thanks to
  @jeremy-loffredo (#1).
- **New for the AquaSky 3.0:** colour presets (8 built in, the lamp's own P1 to P4, up to 20 of your own), an effect
  select and the action `fluvalble.set_auto_program` (#2).
- **New for all models:** the action `fluvalble.save_profile` saves the lamp's professional program under a name of
  your choice (#2).

## 26.12.1 – 03.12.2026

- **Fix:** in mode `professional`, light commands started from the old manual mix instead of what the light shows.
  Only brightness brightened the old mix, only a colour took the old mix's brightness, `set_channels` filled the
  channels not named with old values, and a transition started from the old mix. They now start from what the
  program shows right now, like the channel sliders already did.
- Checked against Home Assistant 2026.12: works unchanged, no new warnings.

## 26.11.3 – 05.11.2026

- README and project page: new layout, shorter and easier to scan, with one table at the core.

## 26.11.2 – 02.11.2026

- **Fix:** a weather effect (storm, clouds) that was running when Home Assistant restarted never ended: it was saved
  as a lasting wish, its timer was lost, and "hold state" brought the lightning back again and again. The effect is
  no longer saved as the lasting state; its end time is kept, so after a restart it runs for the time left and then
  returns to the previous mix. Turned off or switched to another mode while it runs, the light stays that way when
  the effect ends; an effect the lamp did not take is not kept either.
- **Fix:** unloading the integration while a connection was being set up could leave the connection open on the
  Bluetooth proxy (lamp busy until the proxy restarts). A connection that completes after the stop is now closed,
  and reconnects or idle disconnects started in the background are finished before unloading completes.

## 26.11.1 – 01.11.2026

- **Profiles:** save professional programs as named profiles in Home Assistant and switch between them.
  The FluvalConnect app keeps its profiles on the phone and the lamp only stores the active program, so the app's
  list cannot be read. New button `save_profile` saves the program the lamp holds right now (pick a profile in the
  app, press the button); new select `profile` writes a saved profile into the lamp and switches to professional.
  Up to 20 profiles, kept in the entry options. Entries the integration cannot read are kept as they are.
- Options: once profiles exist, the options open a menu: settings, or rename/delete a profile.
- Reef Nano 4.0: no change to existing unique IDs, entity IDs or behaviour.
- Going back to 26.10.4 keeps the profiles in the entry, but saving the options there removes them.

## 26.10.4 – 22.10.2026

- **Fix:** after a long outage (lamp unreachable for many polls in a row) the retry backoff overflowed
  (`OverflowError` in the coordinator, logged as "Unexpected error fetching fluvalble data"). The backoff now stays
  at 5 minutes however long the lamp is away, and it comes back normally once the lamp answers again.

## 26.10.3 – 19.10.2026

- **More lights:** besides the Reef Nano 4.0 the integration now supports every Fluval light of the current
  Bluetooth generation with five channels on the FFF0 service: Reef 4.0 (546), A-Sky Aqua 1025mm (385),
  Plant 4.0 (545), Plant Nano 4.0 (548), Plant PRO (386) and Siena 2.0 (563). The model is detected from the product
  ID in the Bluetooth advertisement and shown on the device page.
- Plant models get their own channels (Pink, Blue, Cold white, Pure white, Warm white) with matching colour
  conversion from the Plant spectrum; `set_channels` and `set_pro_program` accept the channel names of the model.
- Discovery also accepts advertisements with the company ID bytes `FF 01`.
- Reef Nano 4.0: no change. Same unique IDs, entity IDs, channel names and behaviour.
- Not supported (unchanged): the old encrypted generation (Plant 3.0, Marine 3.0, AquaSky 2.0, Wing Nano …),
  AquaSky 3.0 and Roma & Shaker 2.0. Use MrMooreUK/fluvalble for those.

## 26.10.2 – 19.10.2026

- Signal strength updates throttled; errors in confirmation replies are caught.

## 26.10.1 – 16.10.2026

- New calendar version numbers (year.month.release in that month).
