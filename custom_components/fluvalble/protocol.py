"""Bluetooth protocols for current-generation Fluval LED lights.

Two unencrypted CBOR wire protocols are supported:

1. **FFF0 / SPP** (Reef 4.0, Plant 4.0, Plant PRO, Siena 2.0):
   - Service ``FFF0``, commands written to ``FFF2``, replies notified on ``FFF1``.
   - Command: ``D1`` + CBOR map (e.g. ``D1 A2 01 00 02 F5`` = manual mode, light on).
   - Status: ``D2`` (sometimes ``D1``) + CBOR map, possibly split across notifications.
   - Status request: ``D0 FF``.
   - Clock sync: ``CD`` + Y(2-digit) M D weekday(1=Mon) h m s.
   - Keys: 0 firmware, 1 mode, 2 power, 3–7 channels, 8–12 auto, 13 pro, 14 effect (0–4), 15 timed effects, 52 find.

2. **FACEBD / WiFi-over-BLE** (AquaSky 3.0, product 532, e.g. model 16641):
   - Service ``facebd00-…``, raw CBOR command writes on ``facebd01-…``, raw CBOR state read/notify on ``facebd02-…``.
   - No ``D1``/``D2`` framing byte: payloads are bare CBOR maps.
   - Clock sync: key 102 (Unix epoch milliseconds) and key 101 (UTC offset in minutes).
   - Keys: 99 DST, 100 firmware, 101 tz offset, 102 clock ms, 103 mode, 104 power, 109 effect (0–11),
     110–113 channels (Red, Green, Blue, White), 114–118 auto, 120–122 pro (count, times, levels),
     123 timed effects, 52 find.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final

SERVICE_UUID: Final = "0000fff0-0000-1000-8000-00805f9b34fb"
WRITE_UUID: Final = "0000fff2-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID: Final = "0000fff1-0000-1000-8000-00805f9b34fb"

# Lowercase UUID strings are required for ESPHome / esp-idf Bluetooth proxies, which compare UUIDs case-sensitively.
FACEBD_SERVICE_UUIDS: Final = (
    "facebd00-7261-6262-6974-696f74626c65",
    "facebd00-0000-1000-8000-00805f9b34fb",
)
FACEBD_WRITE_UUIDS: Final = (
    "facebd01-7261-6262-6974-696f74626c65",
    "facebd01-0000-1000-8000-00805f9b34fb",
)
FACEBD_NOTIFY_UUIDS: Final = (
    "facebd02-7261-6262-6974-696f74626c65",
    "facebd02-0000-1000-8000-00805f9b34fb",
    "facebd03-7261-6262-6974-696f74626c65",
    "facebd03-0000-1000-8000-00805f9b34fb",
)
FACEBD_READ_UUIDS: Final = (
    "facebd02-7261-6262-6974-696f74626c65",
    "facebd02-0000-1000-8000-00805f9b34fb",
    "facebd81-7261-6262-6974-696f74626c65",
    "facebd81-0000-1000-8000-00805f9b34fb",
    "facebd80-7261-6262-6974-696f74626c65",
    "facebd80-0000-1000-8000-00805f9b34fb",
)

COMMAND_HEADER: Final = 0xD1
STATUS_HEADER: Final = 0xD2
READ_PARAMS: Final = bytes((0xD0, 0xFF))
CLOCK_OPCODE: Final = 0xCD

KEY_FIRMWARE: Final = 0
KEY_MODE: Final = 1
KEY_POWER: Final = 2
KEY_CHANNELS: Final = (3, 4, 5, 6, 7)
KEY_SUNRISE: Final = 8
KEY_SUNSET: Final = 9
KEY_SLEEP: Final = 10
KEY_DAY_LEVELS: Final = 11
KEY_NIGHT_LEVELS: Final = 12
KEY_PRO: Final = 13
KEY_EFFECT: Final = 14
KEY_EFFECT_SCHEDULE: Final = 15
KEY_FIND: Final = 52

FACEBD_KEY_DST: Final = 99
FACEBD_KEY_FIRMWARE: Final = 100
FACEBD_KEY_TZ_OFFSET: Final = 101
FACEBD_KEY_CLOCK_MS: Final = 102
FACEBD_KEY_MODE: Final = 103
FACEBD_KEY_POWER: Final = 104
FACEBD_KEY_PRESETS: Final = (105, 106, 107, 108)
FACEBD_KEY_EFFECT: Final = 109
FACEBD_KEY_CHANNELS: Final = (110, 111, 112, 113)
FACEBD_KEY_SUNRISE: Final = 114
FACEBD_KEY_SUNSET: Final = 115
FACEBD_KEY_SLEEP: Final = 116
FACEBD_KEY_DAY_LEVELS: Final = 117
FACEBD_KEY_NIGHT_LEVELS: Final = 118
FACEBD_KEY_PRO_COUNT: Final = 120
FACEBD_KEY_PRO_TIMES: Final = 121
FACEBD_KEY_PRO_LEVELS: Final = 122
FACEBD_KEY_EFFECT_SCHEDULE: Final = 123

# Reef order as in the app and the unique_ids channel_1 … channel_5; other models: products.py.
CHANNELS: Final = ("pink", "cyan", "blue", "purple", "cold_white")
MODES: Final = ("manual", "automatic", "professional")
MODE_CODE: Final = {mode: code for code, mode in enumerate(MODES)}

EFFECT_NONE: Final = "off"
# Reihenfolge wie in der App; Anzeige-Namen kommen aus den Übersetzungen.
EFFECTS: Final = {"crescent_moon": 4, "partly_cloudy": 3, "lightning": 1, "sun_and_lightning": 2}
# Namen der alten Integration – werden beim Einschalten weiter angenommen.
OLD_EFFECT_NAMES: Final = {"Crescent moon": 4, "Partly cloudy": 3, "Lightning": 1, "Sun and lightning": 2}
EFFECT_NAMES: Final = {code: name for name, code in EFFECTS.items()}

# AquaSky 3.0 (FACEBD) 11-effect catalogue (FluvalConnect order 1–11).
FACEBD_EFFECTS: Final = {
    "thunderstorm": 1,
    "lightning": 2,
    "sun_and_lightning": 3,
    "colour_cycle": 4,
    "mostly_sunny": 5,
    "partly_sunny": 6,
    "partly_cloudy": 7,
    "mostly_cloudy": 8,
    "full_moon": 9,
    "half_moon": 10,
    "crescent_moon": 11,
}
OLD_FACEBD_EFFECT_NAMES: Final = {
    "Thunderstorm": 1,
    "Lightning": 2,
    "Sun and lightning": 3,
    "Colour cycle": 4,
    "Mostly sunny": 5,
    "Partly sunny": 6,
    "Partly cloudy": 7,
    "Mostly cloudy": 8,
    "Full moon": 9,
    "Half moon": 10,
    "Crescent moon": 11,
}
FACEBD_EFFECT_NAMES: Final = {code: name for name, code in FACEBD_EFFECTS.items()}
ALL_EFFECTS: Final = tuple(dict.fromkeys((*EFFECTS, *FACEBD_EFFECTS)))

EFFECT_SLOTS: Final = 7
FULL_STATUS_KEYS: Final = 14  # so viele Einträge hat eine komplette Zustandsmeldung (App: „> 13“)
MAX_FRAME: Final = 4096
_MAX_ITEMS: Final = 64
_MAX_DEPTH: Final = 8

type Levels = tuple[int, ...]


class ProtocolError(ValueError):
    """Ein Paket passt nicht zum erwarteten Aufbau.

    Errors caused by user input carry ``reason`` (a translation key in ``exceptions``) and its placeholders, so
    Home Assistant can show the whole message in the user's language instead of an English detail.
    """

    def __init__(self, message: str, reason: str | None = None, **placeholders: object) -> None:
        super().__init__(message)
        self.reason = reason
        self.placeholders = {k: str(v) for k, v in placeholders.items()}


# --- CBOR (nur der kleine Teil, den die Lampe benutzt) -------------------------------------------------------


def _head(major: int, value: int) -> bytes:
    if value < 24:
        return bytes(((major << 5) | value,))
    for extra, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
        if value < 1 << (8 * size):
            return bytes(((major << 5) | extra,)) + value.to_bytes(size, "big")
    raise ProtocolError("Zahl zu groß")


def cbor_encode(value: Any) -> bytes:
    if value is None:
        return b"\xf6"
    if isinstance(value, bool):
        return b"\xf5" if value else b"\xf4"
    if isinstance(value, int):
        return _head(0, value) if value >= 0 else _head(1, -1 - value)
    if isinstance(value, bytes | bytearray):
        return _head(2, len(value)) + bytes(value)
    if isinstance(value, str):
        raw = value.encode()
        return _head(3, len(raw)) + raw
    if isinstance(value, list | tuple):
        return _head(4, len(value)) + b"".join(cbor_encode(v) for v in value)
    if isinstance(value, Mapping):
        return _head(5, len(value)) + b"".join(cbor_encode(k) + cbor_encode(v) for k, v in value.items())
    raise ProtocolError(f"Typ {type(value).__name__} wird nicht unterstützt")


def _read_length(data: bytes, pos: int) -> tuple[int, int]:
    extra = data[pos] & 0x1F
    if extra < 24:
        return extra, pos + 1
    size = {24: 1, 25: 2, 26: 4, 27: 8}.get(extra)
    if size is None:
        raise ProtocolError(f"Länge {extra} wird nicht unterstützt")
    end = pos + 1 + size
    if end > len(data):
        raise ProtocolError("abgeschnitten")
    return int.from_bytes(data[pos + 1 : end], "big"), end


def cbor_decode(data: bytes, pos: int = 0, depth: int = 0) -> tuple[Any, int]:
    """Einen Wert ab `pos` lesen → (Wert, Position danach). Unvollständige Daten → ProtocolError."""
    if depth > _MAX_DEPTH:
        raise ProtocolError("zu tief verschachtelt")
    if pos >= len(data):
        raise ProtocolError("abgeschnitten")
    item = data[pos]
    major = item >> 5
    if item in (0xF4, 0xF5):
        return item == 0xF5, pos + 1
    if item == 0xF6:
        return None, pos + 1
    if major in (0, 1):
        value, pos = _read_length(data, pos)
        return (value if major == 0 else -1 - value), pos
    if major in (2, 3):
        length, pos = _read_length(data, pos)
        if length > MAX_FRAME or pos + length > len(data):
            raise ProtocolError("abgeschnitten")
        raw = data[pos : pos + length]
        return (bytes(raw) if major == 2 else raw.decode("utf-8", "replace")), pos + length
    if major in (4, 5):
        length, pos = _read_length(data, pos)
        if length > _MAX_ITEMS:
            raise ProtocolError("zu viele Einträge")
        if major == 4:
            items = []
            for _ in range(length):
                value, pos = cbor_decode(data, pos, depth + 1)
                items.append(value)
            return items, pos
        result: dict[Any, Any] = {}
        for _ in range(length):
            key, pos = cbor_decode(data, pos, depth + 1)
            value, pos = cbor_decode(data, pos, depth + 1)
            if isinstance(key, list | dict):
                raise ProtocolError("ungültiger Schlüssel")
            result[key] = value
        return result, pos
    raise ProtocolError(f"Typ 0x{item:02x} wird nicht unterstützt")


# --- Befehle ---------------------------------------------------------------------------------------------------


def command(values: Mapping[int, Any]) -> bytes:
    """Befehl ``D1`` + CBOR-Map."""
    if not values:
        raise ProtocolError("leerer Befehl")
    return bytes((COMMAND_HEADER,)) + cbor_encode(dict(values))


def facebd_command(values: Mapping[int, Any]) -> bytes:
    """Raw CBOR map command for FACEBD (AquaSky 3.0) controllers."""
    if not values:
        raise ProtocolError("leerer Befehl")
    return cbor_encode(dict(values))


def clamp(value: float) -> int:
    return max(0, min(100, round(value)))


def channel_values(levels: Levels, keys: tuple[int, ...] = KEY_CHANNELS) -> dict[int, int]:
    return {key: clamp(level) for key, level in zip(keys, levels, strict=True)}


def clock_packet(now: datetime) -> bytes:
    """Uhr der Lampe stellen (wie die App direkt nach dem Verbinden)."""
    return bytes((CLOCK_OPCODE, now.year % 100, now.month, now.day, now.isoweekday(), now.hour, now.minute, now.second))


def facebd_clock_packets(now: datetime) -> list[bytes]:
    """FACEBD clock sync: Unix epoch milliseconds (key 102) and UTC offset in minutes (key 101)."""
    millis = int(now.timestamp() * 1000)
    offset = now.utcoffset()
    minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    return [
        facebd_command({FACEBD_KEY_CLOCK_MS: millis}),
        facebd_command({FACEBD_KEY_TZ_OFFSET: minutes}),
    ]


def effect_schedule_blob(windows: list[EffectWindow]) -> bytes:
    """Zeitgesteuerte Effekte → immer alle 7 Plätze (leere Plätze = Nullen), wie die App."""
    if len(windows) > EFFECT_SLOTS:
        raise ProtocolError(f"at most {EFFECT_SLOTS} windows", "too_many_windows", max=EFFECT_SLOTS)
    blob = bytearray(EFFECT_SLOTS * 6)
    for index, w in enumerate(windows):
        flags = sum(1 << _day_bit(day) for day in w.weekdays if 0 <= day <= 6) | (0x80 if w.enabled else 0)
        blob[index * 6 : index * 6 + 6] = bytes((flags, w.start // 60, w.start % 60, w.end // 60, w.end % 60, w.effect))
    return bytes(blob)


PRO_MAX_POINTS: Final = 12


def _validate_pro_points(points: list[ProPoint], channel_count: int) -> list[ProPoint]:
    if not 1 <= len(points) <= PRO_MAX_POINTS:
        raise ProtocolError(f"1 to {PRO_MAX_POINTS} points", "pro_point_count", max=PRO_MAX_POINTS)
    if len({p.time for p in points}) != len(points):
        raise ProtocolError("every time may appear only once", "pro_time_twice")
    if any(len(p.levels) != channel_count for p in points):
        raise ProtocolError(f"{channel_count} channels per point required", "pro_channel_count", count=channel_count)
    return sorted(points, key=lambda q: q.time)


def pro_blob(points: list[ProPoint]) -> bytes:
    """Profi-Programm wie die App (ProFragment): Anzahl, dann je Punkt Stunde, Minute, 5 Kanäle."""
    ordered = _validate_pro_points(points, len(CHANNELS))
    blob = bytearray([len(ordered)])
    for p in ordered:
        blob += bytes((p.time // 60, p.time % 60, *(clamp(v) for v in p.levels)))
    return bytes(blob)


def facebd_pro_values(points: list[ProPoint], channel_count: int = len(FACEBD_KEY_CHANNELS)) -> dict[int, Any]:
    """FACEBD professional program: count (120), times in minutes (121), flattened levels (122)."""
    ordered = _validate_pro_points(points, channel_count)
    return {
        FACEBD_KEY_PRO_COUNT: len(ordered),
        FACEBD_KEY_PRO_TIMES: [p.time for p in ordered],
        FACEBD_KEY_PRO_LEVELS: bytes(clamp(v) for p in ordered for v in p.levels),
    }


def _day_bit(weekday: int) -> int:
    """Wochentag (0 = Montag wie in Python) → Bit in der Lampe (Bit 0 = Sonntag)."""
    return (weekday + 1) % 7


# --- Wire protocol descriptors ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WireProtocol:
    """Wire-format differences between FFF0/SPP and FACEBD Fluval controllers."""

    name: str  # "spp" or "facebd"
    framed: bool
    key_firmware: int
    key_mode: int
    key_power: int
    key_channels: tuple[int, ...]
    key_effect: int
    key_effect_schedule: int
    key_presets: tuple[int, ...] = ()
    key_find: int = KEY_FIND

    def encode_command(self, values: Mapping[int, Any]) -> bytes:
        return command(values) if self.framed else facebd_command(values)

    def channel_values(self, levels: Levels) -> dict[int, int]:
        return channel_values(levels, self.key_channels)

    def clock_packets(self, now: datetime) -> list[bytes]:
        return [clock_packet(now)] if self.framed else facebd_clock_packets(now)

    def encode_auto(self, auto: AutoProgram) -> dict[int, Any]:
        """Encode an AutoProgram into CBOR key/value pairs (FACEBD models only)."""
        if self.framed:
            raise ProtocolError("automatic program not supported by this protocol", "auto_program_not_supported")
        n = len(self.key_channels)
        if not (0 <= auto.sunrise < 1440 and 0 <= auto.sunset < 1440):
            raise ProtocolError("invalid time", "auto_bad_time")
        if not (0 <= auto.sunrise_ramp <= 240 and 0 <= auto.sunset_ramp <= 240):
            raise ProtocolError("ramp must be between 0 and 240 minutes", "auto_bad_ramp", max=240)
        if auto.sleep is not None and not 0 <= auto.sleep < 1440:
            raise ProtocolError("invalid sleep time", "auto_bad_sleep")
        if len(auto.day) != n or len(auto.night) != n:
            raise ProtocolError(f"{n} channels required", "auto_channel_count", count=n)
        day = bytes(clamp(v) for v in auto.day)
        night = bytes(clamp(v) for v in auto.night)
        return {
            FACEBD_KEY_SUNRISE: [auto.sunrise, (auto.sunrise + auto.sunrise_ramp) % 1440],
            FACEBD_KEY_SUNSET: [(auto.sunset - auto.sunset_ramp) % 1440, auto.sunset],
            FACEBD_KEY_SLEEP: 0xFFFF if auto.sleep is None else auto.sleep,
            FACEBD_KEY_DAY_LEVELS: day,
            FACEBD_KEY_NIGHT_LEVELS: night,
        }

    def encode_pro(self, points: list[ProPoint]) -> dict[int, Any]:
        if self.framed:
            return {KEY_PRO: pro_blob(points)}
        return facebd_pro_values(points, len(self.key_channels))

    def decode_auto(self, data: Mapping[Any, Any]) -> AutoProgram | None:
        return decode_auto(data) if self.framed else decode_facebd_auto(data, len(self.key_channels))

    def decode_pro(self, data: Mapping[Any, Any]) -> tuple[ProPoint, ...] | None:
        if self.framed:
            return decode_pro(data.get(KEY_PRO))
        return decode_facebd_pro(data, len(self.key_channels))

    def decode_effect_schedule(self, data: Mapping[Any, Any]) -> tuple[EffectWindow, ...] | None:
        return decode_effect_schedule(data.get(self.key_effect_schedule))

    def is_full_status(self, update: Mapping[Any, Any]) -> bool:
        if self.framed:
            return is_full_status(update)
        return all(k in update for k in (self.key_mode, self.key_power, *self.key_channels))


SPP_PROTOCOL: Final = WireProtocol(
    name="spp",
    framed=True,
    key_firmware=KEY_FIRMWARE,
    key_mode=KEY_MODE,
    key_power=KEY_POWER,
    key_channels=KEY_CHANNELS,
    key_effect=KEY_EFFECT,
    key_effect_schedule=KEY_EFFECT_SCHEDULE,
)
FACEBD_PROTOCOL: Final = WireProtocol(
    name="facebd",
    framed=False,
    key_firmware=FACEBD_KEY_FIRMWARE,
    key_mode=FACEBD_KEY_MODE,
    key_power=FACEBD_KEY_POWER,
    key_channels=FACEBD_KEY_CHANNELS,
    key_effect=FACEBD_KEY_EFFECT,
    key_effect_schedule=FACEBD_KEY_EFFECT_SCHEDULE,
    key_presets=FACEBD_KEY_PRESETS,
)


# --- Rückmeldungen ---------------------------------------------------------------------------------------------


class FrameAssembler:
    """Reassembles CBOR status frames split across multiple BLE notifications (D2-framed or raw FACEBD)."""

    def __init__(self, *, framed: bool = True) -> None:
        self._framed = framed
        self._buffer = b""

    def reset(self) -> None:
        self._buffer = b""

    def _starts_frame(self, chunk: bytes) -> bool:
        return chunk[0] in (STATUS_HEADER, COMMAND_HEADER) if self._framed else (chunk[0] >> 5) == 5

    def _try(self, frame: bytes) -> dict[Any, Any] | None:
        return _try_status(frame, 1 if self._framed else 0)

    def feed(self, chunk: bytes) -> dict[Any, Any] | None:
        """Ein Paket aufnehmen → fertige Zustands-Map oder None (noch unvollständig/ungültig)."""
        if not chunk:
            return None
        if self._starts_frame(chunk):
            # Ein vollständiges neues Paket ersetzt ein liegengebliebenes halbes.
            whole = self._try(chunk)
            if whole is not None or not self._buffer:
                self._buffer = b"" if whole is not None else chunk
                return whole
        if not self._buffer:
            return None  # Fortsetzung ohne Anfang – verwerfen
        self._buffer += chunk
        if len(self._buffer) > MAX_FRAME:
            self._buffer = b""
            return None
        whole = self._try(self._buffer)
        if whole is not None:
            self._buffer = b""
        return whole


def is_full_status(update: Mapping[Any, Any]) -> bool:
    """Komplette Zustandsmeldung? Die App verlangt > 13 Einträge; sicherheitshalber reichen Modus, an/aus und alle
    fünf Kanäle – das hat kein Echo eines einzelnen Befehls (die enthalten nur die geschickten Schlüssel)."""
    return len(update) >= FULL_STATUS_KEYS or all(k in update for k in (KEY_MODE, KEY_POWER, *KEY_CHANNELS))


def _try_status(frame: bytes, offset: int = 1) -> dict[Any, Any] | None:
    try:
        value, end = cbor_decode(frame, offset)
    except ProtocolError:
        return None
    if not isinstance(value, dict) or end != len(frame):
        return None
    return value


@dataclass(frozen=True, slots=True)
class EffectWindow:
    start: int  # Minuten seit Mitternacht
    end: int
    effect: int
    weekdays: tuple[int, ...]  # 0 = Montag
    enabled: bool = True

    def as_dict(self, effect_names: Mapping[int, str] = EFFECT_NAMES) -> dict[str, Any]:
        return {
            "start": _hhmm(self.start),
            "end": _hhmm(self.end),
            "effect": effect_names.get(self.effect, str(self.effect)),
            "weekdays": list(self.weekdays),
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class AutoProgram:
    sunrise: int
    sunrise_ramp: int
    sunset: int
    sunset_ramp: int
    sleep: int | None
    day: Levels
    night: Levels

    def as_dict(self, channels: tuple[str, ...] = CHANNELS) -> dict[str, Any]:
        return {
            "sunrise": _hhmm(self.sunrise),
            "sunrise_ramp_min": self.sunrise_ramp,
            "sunset": _hhmm(self.sunset),
            "sunset_ramp_min": self.sunset_ramp,
            "sleep": _hhmm(self.sleep) if self.sleep is not None else None,
            "day": dict(zip(channels, self.day, strict=True)),
            "night": dict(zip(channels, self.night, strict=True)),
        }


@dataclass(frozen=True, slots=True)
class ProPoint:
    time: int
    levels: Levels

    def as_dict(self, channels: tuple[str, ...] = CHANNELS) -> dict[str, Any]:
        return {"time": _hhmm(self.time), **dict(zip(channels, self.levels, strict=True))}


@dataclass(frozen=True, slots=True)
class LampState:
    """Was die Lampe zuletzt gemeldet hat. Felder, die sie (noch) nicht gemeldet hat, sind None."""

    mode: str | None = None
    power: bool | None = None
    channels: Levels | None = None
    effect: int | None = None
    firmware: int | str | None = None
    auto: AutoProgram | None = None
    pro: tuple[ProPoint, ...] | None = None
    effect_windows: tuple[EffectWindow, ...] | None = None
    presets: dict[int, Levels] = field(default_factory=dict)
    raw: dict[int, Any] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.mode is not None and self.power is not None and self.channels is not None

    @property
    def lit(self) -> bool:
        """Leuchtet tatsächlich etwas? (an und mindestens ein Kanal > 0 oder ein Effekt läuft)"""
        return bool(self.power) and (any(self.channels or ()) or bool(self.effect))

    def merge(self, update: Mapping[Any, Any], proto: WireProtocol = SPP_PROTOCOL) -> LampState:
        """Neue Rückmeldung einarbeiten (die Lampe schickt manchmal nur einen Teil)."""
        raw = {**self.raw, **{k: v for k, v in update.items() if isinstance(k, int)}}
        changes: dict[str, Any] = {"raw": raw}
        mode = update.get(proto.key_mode)
        if isinstance(mode, int) and not isinstance(mode, bool) and 0 <= mode < len(MODES):
            changes["mode"] = MODES[mode]
        power = update.get(proto.key_power)
        if isinstance(power, bool | int):
            changes["power"] = bool(power)
        levels = [update.get(k) for k in proto.key_channels]
        if all(isinstance(v, int) and not isinstance(v, bool) for v in levels):
            changes["channels"] = tuple(clamp(v) for v in levels)  # type: ignore[arg-type]
        elif any(v is not None for v in levels) and self.channels is not None:
            # Teilrückmeldung: nur die genannten Kanäle ersetzen.
            changes["channels"] = tuple(
                clamp(v) if isinstance(v, int) and not isinstance(v, bool) else old
                for v, old in zip(levels, self.channels, strict=True)
            )
        effect = update.get(proto.key_effect)
        if isinstance(effect, int) and not isinstance(effect, bool):
            changes["effect"] = effect
        firmware = update.get(proto.key_firmware)
        if isinstance(firmware, int) and not isinstance(firmware, bool):
            changes["firmware"] = firmware
        elif isinstance(firmware, str) and firmware.strip():
            changes["firmware"] = firmware.strip()
        if (auto := proto.decode_auto(update)) is not None:
            changes["auto"] = auto
        if (pro := proto.decode_pro(update)) is not None:
            changes["pro"] = pro
        if (windows := proto.decode_effect_schedule(update)) is not None:
            changes["effect_windows"] = windows
        if proto.key_presets:
            n = len(proto.key_channels)
            presets = dict(self.presets)
            changed = False
            for slot, key in enumerate(proto.key_presets, start=1):
                if key in update and (preset := _levels(update[key], n)) is not None:
                    presets[slot] = preset
                    changed = True
            if changed:
                changes["presets"] = presets
        return replace(self, **changes)


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _time(hour: int, minute: int) -> int | None:
    return hour * 60 + minute if hour <= 23 and minute <= 59 else None


def _levels(value: Any, count: int = len(CHANNELS)) -> Levels | None:
    if not isinstance(value, bytes) or len(value) < count or any(v > 100 for v in value[:count]):
        return None
    return tuple(value[:count])


def _minute_pair(value: Any, *, sunrise: bool) -> tuple[int, int] | None:
    """Decode a FACEBD ``[start_min, end_min]`` ramp pair → ``(anchor_minute, ramp_minutes)``."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    start, end = value
    if (
        isinstance(start, bool)
        or not isinstance(start, int)
        or isinstance(end, bool)
        or not isinstance(end, int)
        or not 0 <= start < 1440
        or not 0 <= end < 1440
    ):
        return None
    ramp = (end - start) % 1440
    if ramp > 240:
        return None
    return (start if sunrise else end, ramp)


def decode_auto(data: Mapping[Any, Any]) -> AutoProgram | None:
    sunrise, sunset, sleep = data.get(KEY_SUNRISE), data.get(KEY_SUNSET), data.get(KEY_SLEEP)
    day, night = _levels(data.get(KEY_DAY_LEVELS)), _levels(data.get(KEY_NIGHT_LEVELS))
    if not (
        isinstance(sunrise, bytes)
        and len(sunrise) >= 3
        and isinstance(sunset, bytes)
        and len(sunset) >= 3
        and isinstance(sleep, bytes)
        and len(sleep) >= 2
        and day is not None
        and night is not None
    ):
        return None
    rise, set_ = _time(sunrise[0], sunrise[1]), _time(sunset[0], sunset[1])
    if rise is None or set_ is None:
        return None
    return AutoProgram(rise, sunrise[2], set_, sunset[2], _time(sleep[0], sleep[1]), day, night)


def decode_facebd_auto(data: Mapping[Any, Any], channel_count: int = len(FACEBD_KEY_CHANNELS)) -> AutoProgram | None:
    """Decode FACEBD Auto-schedule fields (keys 114–118)."""
    rise = _minute_pair(data.get(FACEBD_KEY_SUNRISE), sunrise=True)
    set_ = _minute_pair(data.get(FACEBD_KEY_SUNSET), sunrise=False)
    raw_sleep = data.get(FACEBD_KEY_SLEEP)
    day = _levels(data.get(FACEBD_KEY_DAY_LEVELS), channel_count)
    night = _levels(data.get(FACEBD_KEY_NIGHT_LEVELS), channel_count)
    if rise is None or set_ is None or day is None or night is None:
        return None
    if isinstance(raw_sleep, bool) or not isinstance(raw_sleep, int):
        return None
    if raw_sleep == 0xFFFF:
        sleep: int | None = None
    elif 0 <= raw_sleep < 1440:
        sleep = raw_sleep
    else:
        return None
    return AutoProgram(rise[0], rise[1], set_[0], set_[1], sleep, day, night)


def decode_pro(blob: Any) -> tuple[ProPoint, ...] | None:
    if not isinstance(blob, bytes) or not blob:
        return None
    count, size = blob[0], 2 + len(CHANNELS)
    if count > 12 or len(blob) < 1 + count * size:
        return None
    points = []
    for i in range(count):
        rec = blob[1 + i * size : 1 + (i + 1) * size]
        minute, levels = _time(rec[0], rec[1]), _levels(rec[2:])
        if minute is None or levels is None:
            return None
        points.append(ProPoint(minute, levels))
    return tuple(points)


def decode_facebd_pro(
    data: Mapping[Any, Any], channel_count: int = len(FACEBD_KEY_CHANNELS)
) -> tuple[ProPoint, ...] | None:
    """Decode FACEBD Professional-schedule fields (keys 120–122).

    AquaSky 3.0 firmware returns keys 121 and 122 as fixed 12-slot padded buffers (12 times, 48 level bytes)
    even when key 120 holds fewer active points, so only the first ``count`` entries are decoded.
    """
    count = data.get(FACEBD_KEY_PRO_COUNT)
    times = data.get(FACEBD_KEY_PRO_TIMES)
    levels = data.get(FACEBD_KEY_PRO_LEVELS)
    if (
        isinstance(count, bool)
        or not isinstance(count, int)
        or not isinstance(times, list)
        or not isinstance(levels, bytes)
    ):
        return None
    if not 0 <= count <= PRO_MAX_POINTS or len(times) < count or len(levels) < count * channel_count:
        return None
    points = []
    for i in range(count):
        minute = times[i]
        if isinstance(minute, bool) or not isinstance(minute, int) or not 0 <= minute < 1440:
            return None
        rec = levels[i * channel_count : (i + 1) * channel_count]
        if any(v > 100 for v in rec):
            return None
        points.append(ProPoint(minute, tuple(rec)))
    return tuple(points)


def decode_effect_schedule(blob: Any) -> tuple[EffectWindow, ...] | None:
    if not isinstance(blob, bytes) or len(blob) % 6 or len(blob) > EFFECT_SLOTS * 6:
        return None
    windows = []
    for offset in range(0, len(blob), 6):
        flags, sh, sm, eh, em, effect = blob[offset : offset + 6]
        if not any((flags, sh, sm, eh, em, effect)):
            continue  # leerer Platz
        start, end = _time(sh, sm), _time(eh, em)
        if start is None or end is None:
            return None
        windows.append(
            EffectWindow(
                start, end, effect, tuple(d for d in range(7) if flags & (1 << _day_bit(d))), bool(flags & 0x80)
            )
        )
    return tuple(windows)
