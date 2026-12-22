"""Zustand der Lampe, Befehle und „gewünschten Zustand halten“.

`state` ist, was die Lampe zuletzt gemeldet hat. `desired` ist, was Home Assistant zuletzt wollte
(Modus, an/aus, Kanäle, Effekt) – gespeichert, damit es auch nach einem Neustart gilt. Meldet die Lampe
etwas anderes (spätes Echo eines alten Befehls, eigene Szene nach dem Einschalten, Stromausfall), stellt
der Koordinator den gewünschten Zustand wieder her – höchstens einmal pro Minute. Abschaltbar über den
Schalter „Zustand halten“.

Die Werte der Entitäten kommen immer von der Lampe. Solange sie seit dem Start nichts gemeldet hat oder
zu lange schweigt, sind die Entitäten „nicht verfügbar“ – nie geratene 0 %/aus.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import itertools
import logging
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import presets as preset_store, profiles as profile_store, protocol
from .ble import FluvalError, FluvalLink
from .const import (
    BACKOFF_AFTER,
    BACKOFF_MAX_STEPS,
    CONF_COLOR_PRESETS,
    CONF_KEEP_CONNECTED,
    CONF_MAC,
    CONF_PREFERRED_PROXY,
    CONF_PRODUCT_ID,
    CONF_PROFILES,
    CONF_WEATHER,
    DEFAULT_KEEP_CONNECTED,
    DOMAIN,
    FADE_MIN_GAP,
    IDLE_DISCONNECT,
    POLL_CONNECTED,
    POLL_MAX,
    POLL_ON_DEMAND,
    PRESETS_MAX,
    PROFILE_NAME_MAX,
    PROFILES_MAX,
    PROXY_AUTO,
    RESTORE_BACKOFF,
    RSSI_STEP,
    SETTLE,
    STALE_CONNECTED,
    STALE_ON_DEMAND,
    STORAGE_VERSION,
    UNREACHABLE_ISSUE,
)
from .products import (
    AQUASKY_PRODUCT,
    DEFAULT_PRODUCT,
    Product,
    has_facebd_service,
    product_for,
    product_id_from_advertisement,
)
from .protocol import (
    CHANNELS,
    KEY_CHANNELS,
    MODE_CODE,
    AutoProgram,
    EffectWindow,
    LampState,
    Levels,
    ProPoint,
    ProtocolError,
)

_LOGGER = logging.getLogger(__name__)

MANUAL = "manual"
PROFESSIONAL = "professional"

# Effekte nach Wetter
WEATHER_FX_OFF, WEATHER_FX_STORM, WEATHER_FX_ALL = "off", "storm", "storm_clouds"
STORM_STATES = ("lightning", "lightning-rainy")
CLOUD_STATES = ("partlycloudy", "cloudy")
WEATHER_FX_GAP = timedelta(hours=1)  # höchstens einmal pro Stunde
OFF_LEVELS: Levels = (0, 0, 0, 0, 0)


@dataclass(slots=True)
class Desired:
    mode: str | None = None
    power: bool | None = None
    channels: Levels | None = None
    effect: int = 0
    last_on: Levels | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "power": self.power,
            "channels": list(self.channels) if self.channels else None,
            "effect": self.effect,
            "last_on": list(self.last_on) if self.last_on else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], channel_count: int = len(CHANNELS)) -> Desired:
        def levels(v: Any) -> Levels | None:
            if isinstance(v, list) and len(v) == channel_count:
                return tuple(protocol.clamp(x) for x in v)
            return None

        mode = data.get("mode")
        power = data.get("power")
        return cls(
            mode=mode if mode in protocol.MODES else None,
            power=power if isinstance(power, bool) else None,
            channels=levels(data.get("channels")),
            effect=int(data.get("effect") or 0),
            last_on=levels(data.get("last_on")),
        )


@dataclass(slots=True)
class Stats:
    restores: int = 0
    failures_in_row: int = 0
    last_error: str | None = None
    log: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ChannelBatch:
    """Sliders set at the same moment (a scene, several entities as target): one common command."""

    levels: dict[int, int] = field(default_factory=dict)
    waiting: int = 0
    sent: bool = False
    error: HomeAssistantError | None = None


def _input_error(err: protocol.ProtocolError, fallback: str) -> HomeAssistantError:
    """Rejected user input → own translation key per reason; unknown reasons keep the generic key with the detail."""
    if err.reason:
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key=err.reason, translation_placeholders=err.placeholders or None
        )
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=fallback, translation_placeholders={"error": str(err)}
    )


def unreachable_issue_id(entry: ConfigEntry) -> str:
    return f"unreachable_{entry.entry_id}"


class FluvalCoordinator(DataUpdateCoordinator[LampState]):
    """Fragt die Lampe ab, nimmt ihre Meldungen an und führt alle Befehle aus."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.keep_connected = bool(entry.options.get(CONF_KEEP_CONNECTED, DEFAULT_KEEP_CONNECTED))
        self._base_interval = POLL_CONNECTED if self.keep_connected else POLL_ON_DEMAND
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=self._base_interval,
            always_update=True,
        )
        self.address: str = entry.data[CONF_MAC].upper()
        self.product: Product = self._detect_product(hass, entry)
        self.link = FluvalLink(
            hass, self.address, entry.title, self._on_status, self._on_link_change, proto=self.product.wire
        )
        preferred = entry.options.get(CONF_PREFERRED_PROXY, PROXY_AUTO)
        self.link.preferred = None if preferred == PROXY_AUTO else str(preferred).upper()
        self.state = LampState()
        self.desired = Desired()
        self.weather_fx = WEATHER_FX_OFF
        self.weather_fx_minutes = 10
        self._fx_cancel: CALLBACK_TYPE | None = None
        self._fx_effect = 0  # Effekt, den das Wetter gerade gestartet hat
        self._fx_until: datetime | None = None  # when the running weather effect ends (kept across restarts)
        self._fx_last: datetime | None = None
        self.hold = True
        self.stats = Stats()
        self.last_contact: datetime | None = None
        self.started = dt_util.utcnow()
        self.rssi: int | None = None
        self.advert_source: str | None = None
        self.clock_synced: datetime | None = None
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._adopt = False
        self._last_command: datetime | None = None
        self._last_restore: datetime | None = None
        self._commanding = 0
        self._channel_batch: ChannelBatch | None = None  # sliders waiting to be sent
        self._channel_lock = asyncio.Lock()
        self._fade: asyncio.Task[None] | None = None
        self._fade_goal: tuple[Levels, datetime, Levels] | None = None  # running transition: target, end, start
        self._fade_resume = False  # a restart interrupted it: go on with the first contact
        self._idle_unsub: CALLBACK_TYPE | None = None
        self._reconnect_unsub: CALLBACK_TYPE | None = None
        self._stopping = False
        self.object_prefix = "fluval"

    def _detect_product(self, hass: HomeAssistant, entry: ConfigEntry) -> Product:
        """Model from the entry (product ID or FACEBD service), else from the advertisement, else Reef Nano 4.0."""
        if (product := product_for(entry.data.get(CONF_PRODUCT_ID))) is not None:
            return product
        if has_facebd_service(entry.data.get("service_uuids") or (), entry.data.get("service_data") or {}):
            return AQUASKY_PRODUCT
        info = bluetooth.async_last_service_info(hass, self.address, connectable=False)
        if info is not None:
            if (product := product_for(product_id_from_advertisement(info.manufacturer_data))) is not None:
                return product
            if has_facebd_service(info.service_uuids, info.service_data):
                return AQUASKY_PRODUCT
        return DEFAULT_PRODUCT

    # --- Start/Stopp ----------------------------------------------------------------------------------------

    async def async_start(self) -> None:
        stored = await self._store.async_load()
        self._adopt = stored is None  # erster Start (auch nach dem Umstieg): Zustand der Lampe übernehmen
        stored = stored or {}
        self.desired = Desired.from_dict(stored.get("desired") or {}, len(self.product.channels))
        self.hold = bool(stored.get("hold", True))
        self.weather_fx = str(stored.get("weather_fx", WEATHER_FX_OFF))
        self.weather_fx_minutes = int(stored.get("weather_fx_minutes", 10))
        self._resume_weather_effect(stored.get("weather_fx_running"))
        self._fade_goal = self._stored_fade(stored.get("fade"))
        self._fade_resume = self._fade_goal is not None
        if skipped := len(profile_store.unreadable(self.config_entry.options, len(self.product.channels))):
            # Not shown, but kept in the options as they are (profile_store.dump); say so instead of silently.
            self.note(f"{skipped} unreadable profiles in the options skipped", logging.WARNING)
        if skipped_presets := len(preset_store.unreadable(self.config_entry.options, len(self.product.channels))):
            self.note(f"{skipped_presets} unreadable color presets in the options skipped", logging.WARNING)
        if weather := self.config_entry.options.get(CONF_WEATHER):
            self.config_entry.async_on_unload(async_track_state_change_event(self.hass, weather, self._weather_event))
        self.config_entry.async_on_unload(
            bluetooth.async_register_callback(
                self.hass,
                self._on_advertisement,
                bluetooth.BluetoothCallbackMatcher(address=self.address, connectable=False),
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        )
        if (info := bluetooth.async_last_service_info(self.hass, self.address, connectable=False)) is not None:
            self.rssi, self.advert_source = info.rssi, info.source
        self.config_entry.async_on_unload(async_track_time_change(self.hass, self._program_tick, second=5))
        # Verbinden dauert über Proxys gern 10–40 s – im Hintergrund, damit Home Assistant nicht wartet.
        self.config_entry.async_create_background_task(self.hass, self.async_refresh(), f"{DOMAIN} erster Abruf")

    @callback
    def _program_tick(self, _now: datetime) -> None:
        """Jede Minute: im Profi-Modus die Anzeige dem Programm nachführen."""
        if self.program_levels() is not None:
            self.async_update_listeners()

    async def async_stop(self) -> None:
        self._stopping = True
        goal = self._fade_goal
        self._cancel_fade()
        self._fade_goal = goal  # stored, the transition goes on after the restart
        if self._fx_cancel:
            self._fx_cancel()
        await self._store.async_save(self._snapshot())  # nicht auf das verzögerte Speichern warten (Neuladen)
        for unsub in (self._idle_unsub, self._reconnect_unsub):
            if unsub:
                unsub()
        await self.link.stop()

    def _save(self) -> None:
        if self._stopping:
            return  # async_stop wrote the last state
        self._store.async_delay_save(self._snapshot, 2)

    def _snapshot(self) -> dict[str, Any]:
        desired = self.desired.as_dict()
        running = None
        if self._weather_effect_running and self._fx_until is not None:
            # A weather effect is temporary: the lasting wish is what was set before it. Its end time is
            # stored separately, so a restart resumes the effect for the time left and then ends it.
            desired["effect"] = 0
            running = {"effect": self._fx_effect, "until": self._fx_until.isoformat()}
        return {
            "desired": desired,
            "hold": self.hold,
            "weather_fx": self.weather_fx,
            "weather_fx_minutes": self.weather_fx_minutes,
            "weather_fx_running": running,
            "fade": {
                "levels": list(self._fade_goal[0]),
                "until": self._fade_goal[1].isoformat(),
                "start": list(self._fade_goal[2]),
            }
            if self._fade_goal
            else None,
        }

    def _stored_fade(self, data: Any) -> tuple[Levels, datetime, Levels] | None:
        """Target, end and start of a transition that was running when Home Assistant stopped."""
        if not isinstance(data, dict):
            return None
        levels, start = data.get("levels"), data.get("start")
        until = dt_util.parse_datetime(str(data.get("until") or ""))
        if not isinstance(levels, list) or not isinstance(start, list) or len(levels) != len(start):
            return None
        if len(levels) != len(self.product.channels) or until is None or until.tzinfo is None:
            return None
        return tuple(int(v) for v in levels), until, tuple(int(v) for v in start)

    def note(self, text: str, level: int = logging.INFO) -> None:
        """Entry in the diagnostics log (last 30) and in the HA log at the given level; texts in English."""
        stamp = dt_util.now().strftime("%d.%m. %H:%M:%S")
        self.stats.log = [*self.stats.log[-29:], f"{stamp} {text}"]
        _LOGGER.log(level, "%s: %s", self.config_entry.title, text)

    # --- Verfügbarkeit ---------------------------------------------------------------------------------------

    @property
    def fresh(self) -> bool:
        """Sind die letzten Werte der Lampe noch gültig?"""
        if self.link.connected:
            return True
        stale = STALE_CONNECTED if self.keep_connected else STALE_ON_DEMAND
        return self.last_contact is not None and dt_util.utcnow() - self.last_contact < stale

    @property
    def available(self) -> bool:
        return self.state.complete and self.fresh

    @property
    def levels(self) -> Levels:
        return self.state.channels or self.desired.channels or self.product.off_levels

    # --- Abfrage ---------------------------------------------------------------------------------------------

    async def _async_update_data(self) -> LampState:
        try:
            if self.link.should_return:
                # Läuft über einen Ersatz-Proxy: kurz trennen, damit der bevorzugte wieder zum Zug kommt.
                self.note(f"back to the preferred proxy (was {self.link.source})")
                await self.link.disconnect()
            await self.link.status()
            if self.clock_synced is None or dt_util.utcnow() - self.clock_synced > timedelta(hours=24):
                await self.async_sync_clock()
        except FluvalError as err:
            self._failure(err)
            if self.state.complete and self.fresh:
                return self.state
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="unreachable", translation_placeholders={"error": str(err)}
            ) from err
        self._success()
        if self._fade_resume and self.state.complete:
            self._resume_fade()
        return self.state

    @property
    def _removed(self) -> bool:
        """Entry deleted: a poll or command still running must not bring its files or repair notices back."""
        return self.hass.config_entries.async_get_entry(self.config_entry.entry_id) is None

    def _failure(self, err: FluvalError) -> None:
        self.stats.failures_in_row += 1
        self.stats.last_error = str(err)
        if self.stats.failures_in_row >= BACKOFF_AFTER:
            # Cap the exponent: after a long outage 2**n times the interval overflowed timedelta.
            steps = min(self.stats.failures_in_row - BACKOFF_AFTER + 1, BACKOFF_MAX_STEPS)
            self.update_interval = min(POLL_MAX, self._base_interval * 2**steps)
        since = self.last_contact or self.started
        if dt_util.utcnow() - since >= UNREACHABLE_ISSUE and not self._removed:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="unreachable",
                translation_placeholders={
                    "name": self.config_entry.title,
                    "minutes": str(round((dt_util.utcnow() - since).total_seconds() / 60)),
                    "error": str(err),
                },
            )

    def _success(self) -> None:
        if self.stats.failures_in_row >= BACKOFF_AFTER:
            self.note(f"reachable again after {self.stats.failures_in_row} failed attempts")
        self.stats.failures_in_row = 0
        self.update_interval = self._base_interval
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        self._touch_idle()

    @property
    def _issue_id(self) -> str:
        return unreachable_issue_id(self.config_entry)

    # --- Meldungen der Lampe ---------------------------------------------------------------------------------

    @callback
    def _on_status(self, update: dict[Any, Any]) -> None:
        w = self.product.wire
        self.state = self.state.merge(update, w)
        self.last_contact = dt_util.utcnow()
        if self.state.firmware is not None and (w.is_full_status(update) or not w.framed):
            self._update_firmware(self.state.firmware)
        if self._adopt and self.state.complete:
            self._adopt = False
            self.desired = Desired(
                mode=self.state.mode,
                power=self.state.power,
                channels=self.state.channels,
                effect=self.state.effect or 0,
                last_on=self.state.channels if any(self.state.channels or ()) else None,
            )
            self.note(f"took over the state of the lamp: {self._describe(self.state)}")
            self._save()
        if not self.link.busy and not self._commanding:
            # Von selbst gesendete Meldung (nicht Antwort auf unsere Abfrage): sofort zeigen; das Prüfen
            # (`_schedule_maintain`) übernimmt `async_update_listeners`, das hier mit aufgerufen wird.
            self.async_set_updated_data(self.state)

    def async_update_listeners(self) -> None:
        super().async_update_listeners()
        if self.last_update_success or self.state.complete:
            self._schedule_maintain()

    @callback
    def _on_link_change(self) -> None:
        if self._stopping:
            return
        self.async_update_listeners()
        if self.keep_connected and not self.link.connected and self._reconnect_unsub is None:
            # Getrennt: in ein paar Sekunden neu verbinden (nicht sofort – der Proxy braucht einen Moment).
            self._reconnect_unsub = async_call_later(self.hass, 3, self._reconnect)

    @callback
    def _reconnect(self, _now: datetime) -> None:
        self._reconnect_unsub = None
        if not self._stopping and not self.link.connected:
            # Bound to the entry: unloading waits for it instead of leaving it running (not cancelled, as
            # aborting a connect leaves an orphaned proxy connection).
            self.config_entry.async_create_task(self.hass, self.async_request_refresh(), f"{DOMAIN} reconnect")

    @callback
    def _on_advertisement(self, info: bluetooth.BluetoothServiceInfoBleak, _change: bluetooth.BluetoothChange) -> None:
        previous = (self.rssi, self.advert_source)
        self.rssi, self.advert_source = info.rssi, info.source
        if self.keep_connected and not self.link.connected and not self.link.busy and not self._stopping:
            # Die Lampe wirbt nur, wenn niemand verbunden ist – also ist sie gerade frei.
            self.config_entry.async_create_task(self.hass, self.async_request_refresh(), f"{DOMAIN} connect")
        # Werbepakete kommen im Sekundentakt: Entitäten nur bei sichtbarer Änderung schreiben (anderer Proxy oder
        # RSSI um mehr als RSSI_STEP); der aktuelle Wert geht mit der nächsten Abfrage ohnehin mit.
        if previous[0] is None or previous[1] != info.source or abs(info.rssi - previous[0]) > RSSI_STEP:
            super().async_update_listeners()

    def _update_firmware(self, firmware: int | str) -> None:
        reg = dr.async_get(self.hass)
        device = reg.async_get_device_by_identifier((DOMAIN, self.address), self.config_entry.entry_id)
        if device is not None and device.sw_version != str(firmware):
            reg.async_update_device(device.id, sw_version=str(firmware))

    def _touch_idle(self) -> None:
        """Ohne „Verbindung halten“: nach kurzer Ruhe trennen, damit die Fluval-App verbinden kann."""
        if self.keep_connected:
            return
        if self._idle_unsub:
            self._idle_unsub()

        @callback
        def idle(_now: datetime) -> None:
            self._idle_unsub = None
            if not self.link.busy:
                self.config_entry.async_create_task(self.hass, self.link.disconnect(), f"{DOMAIN} idle disconnect")

        self._idle_unsub = async_call_later(self.hass, IDLE_DISCONNECT, idle)

    # --- Zustand halten --------------------------------------------------------------------------------------

    @callback
    def _schedule_maintain(self) -> None:
        if not self._frames_to_restore():
            return
        self.config_entry.async_create_background_task(self.hass, self._maintain(), f"{DOMAIN} Zustand halten")

    def _frames_to_restore(self) -> list[dict[int, Any]]:
        want, have = self.desired, self.state
        now = dt_util.utcnow()
        if (
            not self.hold
            or self._stopping
            or not have.complete
            or self.link.busy
            or self._commanding
            or (self._fade is not None and not self._fade.done())
            or (self._last_command is not None and now - self._last_command < SETTLE)
            or (self._last_restore is not None and now - self._last_restore < RESTORE_BACKOFF)
        ):
            return []
        w = self.product.wire
        frames: list[dict[int, Any]] = []
        if want.mode is not None and have.mode != want.mode:
            frames.append({w.key_mode: MODE_CODE[want.mode]})
        if want.mode != MANUAL or want.power is None:
            return frames
        if not want.power:
            if have.power:
                frames.append({w.key_power: False})
            return frames
        if not have.power:
            frames.append({w.key_power: True})
        if want.effect and have.effect != want.effect:
            frames.append({w.key_effect: want.effect})
        elif not want.effect and want.channels is not None and (have.channels != want.channels or have.effect):
            frames.append({**w.channel_values(want.channels), w.key_effect: 0})
        return frames

    async def _maintain(self) -> None:
        frames = self._frames_to_restore()
        if not frames:
            return
        self._last_restore = dt_util.utcnow()
        self.stats.restores += 1
        self.note(f"lamp differs ({self._describe(self.state)}), restoring: {self._describe_desired()}")
        try:
            await self._send(frames)
        except FluvalError as err:
            _LOGGER.debug("Wiederherstellen gescheitert: %s", err)
        self.async_set_updated_data(self.state)

    def _describe(self, s: LampState) -> str:
        # English: also shown inside the translated error "not_confirmed".
        parts = [s.mode or "?", "on" if s.power else "off"]
        if s.channels:
            parts.append("/".join(str(v) for v in s.channels))
        if s.effect:
            parts.append(f"effect {self.product.effect_names.get(s.effect, s.effect)}")
        return " ".join(parts)

    def _describe_desired(self) -> str:
        d = self.desired
        return self._describe(LampState(mode=d.mode, power=d.power, channels=d.channels, effect=d.effect))

    # --- Befehle ---------------------------------------------------------------------------------------------

    async def _send(self, frames: list[dict[int, Any]]) -> None:
        self._commanding += 1
        try:
            for frame in frames:
                await self.link.send(frame)
        finally:
            self._commanding -= 1
            self._last_command = dt_util.utcnow()
        self._success()

    async def _command(self, frames: list[dict[int, Any]], check: Callable[[LampState], bool]) -> None:
        """Befehl schicken, Übernahme prüfen, notfalls einmal wiederholen; Fehler als HomeAssistantError."""
        try:
            await self._send(frames)
            if not check(self.state):
                self.note(f"lamp did not take the command ({self._describe(self.state)}), second try")
                await self._send(frames)
        except FluvalError as err:
            self.stats.last_error = str(err)
            self.async_set_updated_data(self.state)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=err.key, translation_placeholders={"error": str(err)}
            ) from err
        self.async_set_updated_data(self.state)
        if not check(self.state):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_confirmed",
                translation_placeholders={"state": self._describe(self.state)},
            )

    def _manual_prefix(self) -> list[dict[int, Any]]:
        w = self.product.wire
        return [] if self.state.mode == MANUAL else [{w.key_mode: MODE_CODE[MANUAL]}]

    async def async_set_levels(self, levels: Levels, *, cancel_fade: bool = True, step: bool = False) -> None:
        """Kanäle setzen. > 0 schaltet ein, alles 0 schaltet aus (die Lampe bleibt sonst leicht an).

        `step`: a transition step, so it does not become the mix for turn_on.
        """
        if cancel_fade:
            self._cancel_fade()
        w = self.product.wire
        levels = tuple(protocol.clamp(v) for v in levels)
        on = any(levels)
        frames = self._manual_prefix()
        if on and not self.state.power:
            frames.append({w.key_power: True})
        frames.append({**w.channel_values(levels), w.key_effect: 0})
        if not on and self.state.power is not False:
            frames.append({w.key_power: False})
        self.desired.mode, self.desired.power, self.desired.channels, self.desired.effect = MANUAL, on, levels, 0
        if on and not step:
            self.desired.last_on = levels
        self._save()
        await self._command(
            frames, lambda s: s.mode == MANUAL and s.channels == levels and bool(s.power) == on and not s.effect
        )

    async def async_set_channel(self, channel: str, value: float) -> None:
        """One slider. The lamp only takes all channels at once, so sliders set at the same moment share a command.

        Each on its own would send the others' old values, and only the last channel of a scene would arrive.
        """
        if (batch := self._channel_batch) is None:
            batch = self._channel_batch = ChannelBatch()
        batch.levels[self.product.channels.index(channel)] = protocol.clamp(value)
        batch.waiting += 1
        try:
            await asyncio.sleep(0)  # let the other sliders of the same scene join
            async with self._channel_lock:
                await self._send_channels(batch)
        finally:
            batch.waiting -= 1
            if not batch.waiting and self._channel_batch is batch:
                self._channel_batch = None  # cancelled before sending: nothing may be left for a later slider

    async def _send_channels(self, batch: ChannelBatch) -> None:
        """Send the common command once; every slider of the batch gets its result."""
        if batch.sent:
            if batch.error is not None:
                raise batch.error
            return
        if self._channel_batch is batch:
            self._channel_batch = None
        # Start from what is shown, so the other channels stay when leaving the professional mode.
        levels = [batch.levels.get(i, shown) for i, shown in enumerate(self.shown_levels)]
        try:
            await self.async_set_levels(tuple(levels))
        except HomeAssistantError as err:
            batch.error = err
            batch.sent = True
            raise
        batch.sent = True  # not when cancelled: then the next slider of the batch sends it

    async def async_set_power(self, on: bool) -> None:
        """Nur ein/aus. Einschalten bringt die zuletzt gewollte Mischung zurück – nie 100 % Weiß."""
        self._cancel_fade()
        w = self.product.wire
        if not on:
            self.desired.power = False
            self._save()
            await self._command([{w.key_power: False}], lambda s: s.power is False)
            return
        if self.state.mode not in (None, MANUAL) and self.desired.mode != MANUAL:
            # Automatik/Profi: nur einschalten, das Programm der Lampe bestimmt die Farbe.
            self.desired.power = True
            self._save()
            await self._command([{w.key_power: True}], lambda s: s.power is True)
            return
        await self.async_set_levels(self.on_levels(), cancel_fade=False)

    def program_levels(self, when: datetime | None = None) -> Levels | None:
        """Im Profi-Modus: was das Programm der Lampe gerade zeigt (zwischen Punkten linear, sonst letzter Punkt)."""
        pro = self.state.pro
        if self.state.mode != PROFESSIONAL or not pro:
            return None
        local = dt_util.as_local(when or dt_util.utcnow())
        minute = local.hour * 60 + local.minute
        points = sorted(pro, key=lambda p: p.time)
        if minute < points[0].time or minute >= points[-1].time:
            return points[-1].levels
        for a, b in itertools.pairwise(points):
            if a.time <= minute < b.time:
                f = (minute - a.time) / (b.time - a.time)
                return _mix(a.levels, b.levels, f)
        return points[-1].levels  # pragma: no cover – durch die Abfrage oben unerreichbar

    @property
    def shown_levels(self) -> Levels:
        """Kanäle für die Anzeige: im Profi-Modus aus dem Programm, sonst die Meldung der Lampe."""
        return self.program_levels() or self.levels

    @property
    def lit(self) -> bool:
        if (program := self.program_levels()) is not None:
            return bool(self.state.power) and (any(program) or bool(self.state.effect))
        return self.state.lit

    def on_levels(self) -> Levels:
        """Womit eingeschaltet wird: was gerade eingestellt ist, sonst die letzte Mischung, sonst dezentes Blau."""
        for candidate in (self.state.channels, self.desired.channels, self.desired.last_on):
            if candidate and any(candidate):
                return candidate
        return self.product.default_on

    async def async_set_effect(self, effect: int) -> None:
        self._cancel_fade()
        if not effect:
            await self.async_set_levels(self.desired.channels or self.on_levels(), cancel_fade=False)
            return
        w = self.product.wire
        frames = self._manual_prefix()
        if not self.state.power:
            frames.append({w.key_power: True})
        frames.append({w.key_effect: effect})
        self.desired.mode, self.desired.power, self.desired.effect = MANUAL, True, effect
        self._save()
        await self._command(frames, lambda s: s.effect == effect and s.power is True)

    # --- Zeitgesteuerte Effekte (in der Lampe gespeichert, wie in der App) ---------------------------------

    async def async_set_timed_effects(self, windows: list[EffectWindow]) -> None:
        """Bis zu 7 Zeitfenster schreiben; leere Liste = alle löschen."""
        try:
            blob = protocol.effect_schedule_blob(windows)
        except ProtocolError as err:
            raise _input_error(err, "bad_windows") from err
        wanted = protocol.decode_effect_schedule(blob)
        await self._command([{self.product.wire.key_effect_schedule: blob}], lambda s: s.effect_windows == wanted)
        self.note(f"timed effects saved: {len(windows)} windows")

    # --- Profi-Programm (Tagesablauf in der Lampe, wie in der App) ----------------------------------------

    async def async_set_pro_program(self, points: list[ProPoint], activate: bool) -> None:
        """Bis zu 12 Stützpunkte schreiben; mit `activate` danach Modus „professional“ – die Lampe läuft selbst."""
        w = self.product.wire
        try:
            frame = w.encode_pro(points)
        except ProtocolError as err:
            raise _input_error(err, "bad_points") from err
        wanted = w.decode_pro(frame)
        await self._command([frame], lambda s: s.pro == wanted)
        self.note(f"professional program saved: {len(points)} points")
        if activate:
            await self.async_set_mode(PROFESSIONAL)

    # --- Automatik-Programm (Sonnenaufgang / Sonnenuntergang / Schlafenszeit in der Lampe) -----------------

    async def async_set_auto_program(self, auto: AutoProgram, activate: bool) -> None:
        """Write sunrise/sunset/sleep and day/night levels to FACEBD lamps; optionally switch to automatic mode."""
        w = self.product.wire
        if w.framed:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="auto_program_not_supported")
        try:
            frame = w.encode_auto(auto)
        except ProtocolError as err:
            raise _input_error(err, "bad_auto") from err
        wanted = w.decode_auto(frame)
        await self._command([frame], lambda s: s.auto == wanted)
        self.note("automatic program saved")
        if activate:
            await self.async_set_mode("automatic")

    # --- Colour presets (built-in per model + onboard lamp P1–P4 + local custom presets) -------------------

    @property
    def color_presets(self) -> list[preset_store.ColorPreset]:
        return preset_store.load(self.config_entry.options, len(self.product.channels))

    def reserved_preset_names(self) -> set[str]:
        return {
            *self.product.presets,
            *(f"Lamp P{slot}" for slot in range(1, len(self.product.onboard_preset_keys) + 1)),
        }

    def all_presets(self) -> dict[str, Levels]:
        """All selectable manual colour presets for this product (built-in, lamp P1–P4, custom)."""
        result: dict[str, Levels] = dict(self.product.presets)
        for slot, levels in sorted(self.state.presets.items()):
            result[f"Lamp P{slot}"] = levels
        reserved = self.reserved_preset_names()
        for preset in self.color_presets:
            if preset.name not in reserved:
                result[preset.name] = preset.levels
        return result

    def active_preset(self) -> str | None:
        """Preset matching the lamp's current manual channel mix, or None."""
        if self.state.mode != MANUAL or not self.state.power or self.state.effect or self.state.channels is None:
            return None
        return next((name for name, levels in self.all_presets().items() if levels == self.state.channels), None)

    async def async_apply_preset(self, name: str) -> None:
        levels = self.all_presets().get(name)
        if levels is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unknown_preset", translation_placeholders={"name": name}
            )
        await self.async_set_levels(levels)

    async def async_save_color_preset(self, name: str) -> str:
        """Save the current channel mix as a local colour preset for preset-capable products."""
        if not self.product.supports_presets:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="presets_not_supported")
        chosen = name.strip()
        if not chosen:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="preset_name_empty")
        if len(chosen) > PROFILE_NAME_MAX:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="profile_name_too_long",
                translation_placeholders={"max": str(PROFILE_NAME_MAX)},
            )
        if not self.state.complete:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_lamp_state")
        saved = self.color_presets
        taken = self.reserved_preset_names() | {p.name for p in saved}
        if chosen in taken:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="preset_name_taken",
                translation_placeholders={"name": chosen},
            )
        if len(saved) >= PRESETS_MAX:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="too_many_presets",
                translation_placeholders={"max": str(PRESETS_MAX)},
            )
        preset = preset_store.ColorPreset(chosen, self.shown_levels)
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={
                **self.config_entry.options,
                CONF_COLOR_PRESETS: preset_store.dump(
                    [*saved, preset], self.config_entry.options, len(self.product.channels)
                ),
            },
        )
        self.note(f'color preset "{chosen}" saved: {preset_store.describe(preset)}')
        self.async_update_listeners()
        return chosen

    # --- Profiles (saved professional programs, like the profiles in the app) ------------------------------

    @property
    def profiles(self) -> list[profile_store.Profile]:
        return profile_store.load(self.config_entry.options, len(self.product.channels))

    def active_profile(self) -> str | None:
        """Saved profile that is running: mode professional and its points match the program in the lamp."""
        # The last raw value, not `state.pro`: that keeps the previous program when the new one is unreadable.
        points = self.product.wire.decode_pro(self.state.raw)
        if self.state.mode != PROFESSIONAL or not points:
            return None
        current = profile_store.normalize(points)
        return next((p.name for p in self.profiles if p.points == current), None)

    async def async_apply_profile(self, name: str) -> None:
        """Write a saved profile as the professional program and switch to mode professional."""
        profile = next((p for p in self.profiles if p.name == name), None)
        if profile is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unknown_profile", translation_placeholders={"name": name}
            )
        self.note(f'loading profile "{name}"')
        await self.async_set_pro_program(list(profile.points), activate=True)

    async def async_save_profile(self, name: str | None = None) -> str:
        """Save the professional program the lamp holds right now (e.g. picked in the app) as a new profile."""
        custom = ""
        if name is not None:
            custom = name.strip()
            if not custom:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="profile_name_empty")
            if len(custom) > PROFILE_NAME_MAX:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="profile_name_too_long",
                    translation_placeholders={"max": str(PROFILE_NAME_MAX)},
                )
        try:
            fresh = await self.link.status()
        except FluvalError as err:
            self.stats.last_error = str(err)
            self.async_set_updated_data(self.state)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=err.key, translation_placeholders={"error": str(err)}
            ) from err
        self._success()
        self.async_set_updated_data(self.state)
        # Only this answer counts: `state` keeps the previous program if the pro keys are missing or unreadable.
        w = self.product.wire
        points = w.decode_pro(fresh)
        if points is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="pro_unreadable")
        if not points:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_pro_program")
        try:
            w.encode_pro(list(points))  # must be writable again (e.g. no time twice)
        except ProtocolError as err:
            raise _input_error(err, "bad_points") from err
        base = "Profile"
        if not custom:
            texts = await async_get_translations(self.hass, self.hass.config.language, "selector", {DOMAIN})
            base = texts.get(f"component.{DOMAIN}.selector.profile_name.options.default", "Profile")
        # From here on no await: the list must be the current one (the options dialog may have changed it meanwhile).
        saved = self.profiles
        current = profile_store.normalize(points)
        if (existing := next((p.name for p in saved if p.points == current), None)) is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="profile_exists", translation_placeholders={"name": existing}
            )
        if len(saved) >= PROFILES_MAX:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="too_many_profiles",
                translation_placeholders={"max": str(PROFILES_MAX)},
            )
        names = {p.name for p in saved}
        if custom and custom in names:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="profile_name_taken",
                translation_placeholders={"name": custom},
            )
        chosen = custom or next(f"{base} {n}" for n in itertools.count(len(saved) + 1) if f"{base} {n}" not in names)
        profile = profile_store.Profile(chosen, current)
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={
                **self.config_entry.options,
                CONF_PROFILES: profile_store.dump(
                    [*saved, profile], self.config_entry.options, len(self.product.channels)
                ),
            },
        )
        self.note(f'profile "{chosen}" saved: {len(profile.points)} points')
        self.async_update_listeners()
        return chosen

    # --- Effekte nach Wetter -----------------------------------------------------------------------------

    def set_weather_fx(self, mode: str | None = None, minutes: int | None = None) -> None:
        if mode is not None:
            self.weather_fx = mode
        if minutes is not None:
            self.weather_fx_minutes = minutes
        self._save()
        self.async_update_listeners()
        self._weather_check()

    def weather_effect(self) -> int:
        """Welcher Effekt zum Wetter passt (0 = keiner)."""
        entity = self.config_entry.options.get(CONF_WEATHER)
        state = self.hass.states.get(entity) if entity else None
        if state is None or self.weather_fx == WEATHER_FX_OFF:
            return 0
        if state.state in STORM_STATES:
            return self.product.effects["lightning"]
        if self.weather_fx == WEATHER_FX_ALL and state.state in CLOUD_STATES:
            return self.product.effects["partly_cloudy"]
        return 0

    @callback
    def _weather_event(self, _event: Any) -> None:
        self._weather_check()

    @callback
    def _weather_check(self) -> None:
        """Gewitter/Wolken draußen → Effekt für ein paar Minuten, höchstens einmal pro Stunde, nur wenn Licht an."""
        effect = self.weather_effect()
        s = self.state
        if not effect or self._fx_effect or not s.lit or s.mode != MANUAL or s.effect:
            return
        now = dt_util.utcnow()
        if self._fx_last and now - self._fx_last < WEATHER_FX_GAP:
            return
        self._fx_last = now
        self._fx_effect = effect
        self._fx_until = now + timedelta(minutes=self.weather_fx_minutes)
        self.config_entry.async_create_background_task(
            self.hass, self._weather_start(effect), f"{DOMAIN} Wetter-Effekt"
        )

    @property
    def _weather_effect_running(self) -> bool:
        """The effect HA wants right now is the one the weather started (nobody chose something else since)."""
        return bool(self._fx_effect) and self.desired.effect == self._fx_effect

    def _resume_weather_effect(self, running: Any) -> None:
        """After a restart: keep the stored weather effect for the time left, then end it as usual."""
        if not isinstance(running, dict):
            return
        try:
            until = dt_util.parse_datetime(str(running.get("until") or ""))
        except ValueError:  # well-formed but impossible date
            return
        effect = running.get("effect")
        if (
            until is None
            or until.tzinfo is None
            or not isinstance(effect, int)
            or isinstance(effect, bool)
            or effect not in self.product.effect_names
        ):
            return
        now = dt_util.utcnow()
        # Never longer than a fresh effect would run (corrupt or far-future end times).
        until = min(until, now + timedelta(minutes=self.weather_fx_minutes))
        self.desired.effect = self._fx_effect = effect
        self._fx_until = until
        self._fx_last = now  # once per hour, counted from the restart
        delay = max(0.0, (until - now).total_seconds())
        self._fx_cancel = async_call_later(self.hass, delay, self._weather_end)

    async def _weather_start(self, effect: int) -> None:
        before = self.desired.effect
        try:
            await self.async_set_effect(effect)
        except HomeAssistantError as err:
            self._fx_effect, self._fx_until = 0, None
            if self.desired.effect == effect:
                # Not taken: forget it, or "hold state" would keep restoring it with no end. Only the effect:
                # mode or power may have been changed by the user meanwhile.
                self.desired.effect = before
                self._save()
            _LOGGER.warning("%s: weather effect not started: %s", self.name, err)
            return
        self.note(f"weather effect {self.product.effect_names.get(effect)} for {self.weather_fx_minutes} minutes")
        assert self._fx_until is not None
        delay = max(0.0, (self._fx_until - dt_util.utcnow()).total_seconds())
        self._fx_cancel = async_call_later(self.hass, delay, self._weather_end)

    @callback
    def _weather_end(self, _now: datetime) -> None:
        effect, self._fx_effect, self._fx_cancel, self._fx_until = self._fx_effect, 0, None, None
        if not effect or self.desired.effect != effect:
            return  # someone chose something else meanwhile
        if self.desired.mode != MANUAL or not self.desired.power:
            # Turned off or switched to another mode meanwhile: keep that, just drop the effect from the wish.
            self.desired.effect = 0
            self._save()
            return
        self.config_entry.async_create_background_task(self.hass, self._weather_stop(), f"{DOMAIN} Wetter-Effekt aus")

    async def _weather_stop(self) -> None:
        try:
            await self.async_set_effect(0)
        except HomeAssistantError as err:
            _LOGGER.warning("%s: weather effect not ended: %s", self.name, err)

    async def async_set_mode(self, mode: str) -> None:
        self._cancel_fade()
        self.desired.mode = mode
        self._save()
        await self._command([{self.product.wire.key_mode: MODE_CODE[mode]}], lambda s: s.mode == mode)

    async def async_identify(self) -> None:
        w = self.product.wire
        await self._packet(w.encode_command({w.key_find: "find"}))

    async def async_sync_clock(self) -> None:
        now = dt_util.now()
        for packet in self.product.wire.clock_packets(now):
            await self._packet(packet)
        self.clock_synced = dt_util.utcnow()

    async def async_reconnect(self) -> None:
        """Verbindung frisch aufbauen (ersetzt das Neuladen der Integration bei hängender Verbindung)."""
        self.note("reconnect requested")
        self.link.reset_preferred()
        await self.link.disconnect()
        await self.async_refresh()
        if not self.link.connected:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="connect_failed",
                translation_placeholders={"error": self.stats.last_error or "?"},
            )

    async def _packet(self, packet: bytes) -> None:
        try:
            await self.link.send_packet(packet)
        except FluvalError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=err.key, translation_placeholders={"error": str(err)}
            ) from err

    def set_hold(self, on: bool) -> None:
        self.hold = on
        self._save()
        self.async_update_listeners()

    # --- Übergänge -------------------------------------------------------------------------------------------

    def _cancel_fade(self) -> None:
        if self._fade and not self._fade.done():
            self._fade.cancel()
        self._fade = None
        self._fade_goal, self._fade_resume = None, False

    @callback
    def _resume_fade(self) -> None:
        """Go on with a transition a restart interrupted, for the time left (none left: straight to the target)."""
        self._fade_resume = False
        if self._fade_goal is None:
            return
        have = self.state
        ours = have.mode == MANUAL and have.power and not have.effect and have.channels is not None
        if not self.hold and not (ours and _on_the_way(have.channels or (), self._fade_goal[2], self._fade_goal[0])):
            self._fade_goal = None  # changed on the lamp meanwhile: that stays
            self._save()
            return
        target, until, _ = self._fade_goal
        start = self.shown_levels if self.state.power else self.product.off_levels
        left = max(0.0, (until - dt_util.utcnow()).total_seconds())
        largest = max(abs(t - c) for t, c in zip(target, start, strict=True))
        steps = max(1, min(int(left / FADE_MIN_GAP), largest))
        self._fade = self.config_entry.async_create_background_task(
            self.hass, self._run_fade(start, target, steps, left / steps, done=0), f"{DOMAIN} Übergang"
        )

    async def async_fade(self, target: Levels, seconds: float | None) -> None:
        """Weich überblenden: Schritte höchstens alle 2 s, der erste sofort (Fehler gehen an den Aufrufer)."""
        self._cancel_fade()
        start = self.shown_levels if self.state.power else self.product.off_levels
        largest = max(abs(t - c) for t, c in zip(target, start, strict=True))
        if not seconds or seconds < FADE_MIN_GAP or largest <= 1:
            await self.async_set_levels(target, cancel_fade=False)
            return
        steps = max(1, min(int(seconds / FADE_MIN_GAP), largest))
        # The mix for turn_on is the target, never a dim step on the way (fading out keeps the old mix).
        if any(target):
            self.desired.last_on = target
        await self.async_set_levels(_mix(start, target, 1 / steps), cancel_fade=False, step=True)
        if steps > 1:
            self._fade_goal = (target, dt_util.utcnow() + timedelta(seconds=seconds - seconds / steps), start)
            self._save()
            self._fade = self.config_entry.async_create_background_task(
                self.hass, self._run_fade(start, target, steps, seconds / steps), f"{DOMAIN} Übergang"
            )

    async def _run_fade(self, start: Levels, target: Levels, steps: int, gap: float, done: int = 1) -> None:
        for i in range(done + 1, steps + 1):
            await self._sleep(gap)
            try:
                await self.async_set_levels(_mix(start, target, i / steps), cancel_fade=False, step=True)
            except HomeAssistantError as err:
                _LOGGER.debug("Übergangsschritt %s/%s gescheitert: %s", i, steps, err)
        if self.state.channels != target:
            try:
                await self.async_set_levels(target, cancel_fade=False, step=True)
            except HomeAssistantError as err:
                _LOGGER.warning("%s: target of the transition not set: %s", self.config_entry.title, err)
                self._fade_resume = True  # once more with the next contact
                return
        self._fade_goal = None
        self._save()

    async def _sleep(self, seconds: float) -> None:
        """Warten über den HA-Zeitplaner (in Tests per Zeitsprung steuerbar)."""
        done: asyncio.Future[None] = self.hass.loop.create_future()

        @callback
        def wake(_now: datetime) -> None:
            if not done.done():
                done.set_result(None)

        cancel = async_call_later(self.hass, seconds, wake)
        try:
            await done
        finally:
            cancel()

    # --- Programme -------------------------------------------------------------------------------------------

    def programs(self) -> dict[str, Any]:
        s = self.state
        return {
            "mode": s.mode,
            "auto": s.auto.as_dict(self.product.channels) if s.auto else None,
            "professional": [p.as_dict(self.product.channels) for p in s.pro] if s.pro is not None else None,
            "timed_effects": [w.as_dict(self.product.effect_names) for w in s.effect_windows]
            if s.effect_windows is not None
            else None,
        }


def _mix(a: Levels, b: Levels, f: float) -> Levels:
    return tuple(round(x + (y - x) * f) for x, y in zip(a, b, strict=True))


__all__ = ["KEY_CHANNELS", "Desired", "FluvalCoordinator"]


def _on_the_way(levels: Levels, start: Levels, target: Levels) -> bool:
    """These levels are a step of the transition from start to target (rounding: 1 % per channel)."""
    largest = max(range(len(target)), key=lambda i: abs(target[i] - start[i]))
    if len(levels) != len(target) or target[largest] == start[largest]:
        return levels == target
    done = (levels[largest] - start[largest]) / (target[largest] - start[largest])
    way = zip(levels, _mix(start, target, done), strict=True)
    return 0 <= done <= 1 and all(abs(have - step) <= 1 for have, step in way)
