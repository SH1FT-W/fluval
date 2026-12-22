"""Fluval AquaSky 3.0 LED (product 532, e.g. model 16641): FACEBD protocol, RGBW colour, discovery and integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakError
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import SOURCE_BLUETOOTH
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.fluvalble import color, light as light_mod, presets as preset_store, profiles, protocol
from custom_components.fluvalble.const import DOMAIN, PRESETS_MAX, PROFILE_NAME_MAX
from custom_components.fluvalble.diagnostics import async_get_config_entry_diagnostics
from custom_components.fluvalble.products import (
    AQUASKY_PRESETS,
    AQUASKY_PRODUCT,
    AQUASKY_XYZ,
    PRODUCTS,
    has_facebd_service,
)
from custom_components.fluvalble.protocol import (
    FACEBD_EFFECT_NAMES,
    FACEBD_EFFECTS,
    FACEBD_KEY_CHANNELS,
    FACEBD_KEY_CLOCK_MS,
    FACEBD_KEY_DAY_LEVELS,
    FACEBD_KEY_EFFECT,
    FACEBD_KEY_EFFECT_SCHEDULE,
    FACEBD_KEY_FIRMWARE,
    FACEBD_KEY_MODE,
    FACEBD_KEY_NIGHT_LEVELS,
    FACEBD_KEY_POWER,
    FACEBD_KEY_PRESETS,
    FACEBD_KEY_PRO_COUNT,
    FACEBD_KEY_PRO_LEVELS,
    FACEBD_KEY_PRO_TIMES,
    FACEBD_KEY_SLEEP,
    FACEBD_KEY_SUNRISE,
    FACEBD_KEY_SUNSET,
    FACEBD_KEY_TZ_OFFSET,
    FACEBD_PROTOCOL,
    SPP_PROTOCOL,
    AutoProgram,
    EffectWindow,
    FrameAssembler,
    LampState,
    ProPoint,
    ProtocolError,
)

from .conftest import MAC, UID, FakeChar

AQUASKY_AD = "ff0e" + MAC.replace(":", "").lower() + "021400"  # product 0x0214 = 532
FACEBD_SERVICE = "facebd00-7261-6262-6974-696f74626c65"
FACEBD_WRITE = "facebd01-7261-6262-6974-696f74626c65"
FACEBD_STATE = "facebd02-7261-6262-6974-696f74626c65"
FACEBD_NOTIFY_EXTRA = "facebd03-7261-6262-6974-696f74626c65"
FACEBD_WAKE_BAD = "facebd81-7261-6262-6974-696f74626c65"


def aquasky_adv(
    *,
    address: str = MAC,
    name: str = "AquaSky3.0_000001",
    manufacturer: dict[int, bytes] | None = None,
    service_uuids: list[str] | None = None,
    service_data: dict[str, bytes] | None = None,
) -> BluetoothServiceInfoBleak:
    mdata = {65535: bytes.fromhex(AQUASKY_AD)} if manufacturer is None else manufacturer
    uuids = [FACEBD_SERVICE] if service_uuids is None else service_uuids
    sdata = {} if service_data is None else service_data
    adv = AdvertisementData(name, mdata, sdata, uuids, None, -60, ())
    return BluetoothServiceInfoBleak(
        name=name,
        address=address,
        rssi=-60,
        manufacturer_data=mdata,
        service_data=sdata,
        service_uuids=uuids,
        source="local",
        device=BLEDevice(address, name, {}),
        advertisement=adv,
        connectable=True,
        time=0,
        tx_power=None,
    )


class FakeFacebdServices:
    """Simulated FACEBD GATT table with optional uppercase UUIDs (for case-insensitive lookup tests)."""

    def __init__(self, lamp: FakeFacebdLamp) -> None:
        self.lamp = lamp
        if lamp.without_facebd:
            self.chars: dict[str, FakeChar] = {}
            self._service_list: list[Any] = [
                type("S", (), {"uuid": "00001800-0000-1000-8000-00805f9b34fb", "characteristics": ()})()
            ]
            return
        w_uuid = FACEBD_WRITE.upper() if lamp.uppercase_uuids else FACEBD_WRITE
        s_uuid = FACEBD_STATE.upper() if lamp.uppercase_uuids else FACEBD_STATE
        write_props = ["write"] if lamp.write_with_response else ["write", "write-without-response"]
        self.chars = {
            w_uuid: FakeChar(w_uuid, write_props),
            s_uuid: FakeChar(s_uuid, ["read", "notify"]),
            FACEBD_NOTIFY_EXTRA: FakeChar(FACEBD_NOTIFY_EXTRA, ["notify"]),
            FACEBD_WAKE_BAD: FakeChar(FACEBD_WAKE_BAD, ["read"]),
        }
        self._service_list = [
            type("S", (), {"uuid": FACEBD_SERVICE, "characteristics": list(self.chars.values())})(),
        ]

    def get_characteristic(self, uuid: str) -> FakeChar | None:
        # Simulate case-sensitive proxy lookup when uppercase_uuids is enabled so fallback scanning is exercised.
        return self.chars.get(uuid)

    def __iter__(self):
        return iter(self._service_list)


class FakeFacebdClient:
    """Simulated BleakClient talking raw CBOR over FACEBD characteristics."""

    def __init__(self, lamp: FakeFacebdLamp, disconnected_callback: Callable[[Any], None]) -> None:
        self.lamp = lamp
        self._cb = disconnected_callback
        self.is_connected = True
        self.services = FakeFacebdServices(lamp)
        self.mtu_size = 23
        self._notifies: dict[str, Callable[[Any, bytearray], None]] = {}
        self._buffer = b""
        self._connected_scanner = type("Scanner", (), {"name": lamp.via_name, "source": lamp.via})()

    async def start_notify(self, uuid: str, callback: Callable[[Any, bytearray], None]) -> None:
        if uuid.lower() == FACEBD_NOTIFY_EXTRA and self.lamp.fail_extra_notify:
            raise BleakError("Notify not supported on facebd03")
        self._notifies[uuid.lower()] = callback

    async def read_gatt_char(self, char: FakeChar) -> bytearray:
        if not self.is_connected:
            raise BleakError("Not connected")
        if char.uuid.lower() == FACEBD_WAKE_BAD:
            raise BleakError("Read not permitted on facebd81")
        if self.lamp.read_fails or self.lamp.silent:
            raise BleakError("Read failed")
        if self.lamp.stale_reads:
            self.lamp.stale_reads -= 1
            return bytearray(protocol.cbor_encode(self.lamp.stale_status or self.lamp.full_status()))
        if self.lamp.late:
            self.lamp.late -= 1
            return bytearray()
        if self.lamp.split_status:
            # Return partial map on read and push the rest as notifications (matching real hardware captures).
            part1 = {
                FACEBD_KEY_FIRMWARE: self.lamp.firmware,
                FACEBD_KEY_MODE: self.lamp.mode,
                FACEBD_KEY_POWER: self.lamp.power,
            }
            part2 = {
                FACEBD_KEY_EFFECT: self.lamp.effect,
                **dict(zip(FACEBD_KEY_CHANNELS, self.lamp.channels, strict=True)),
                FACEBD_KEY_SUNRISE: self.lamp.sunrise,
                FACEBD_KEY_SUNSET: self.lamp.sunset,
                FACEBD_KEY_SLEEP: self.lamp.sleep,
                FACEBD_KEY_DAY_LEVELS: self.lamp.day,
                FACEBD_KEY_NIGHT_LEVELS: self.lamp.night,
                FACEBD_KEY_PRO_COUNT: self.lamp.pro_count,
                FACEBD_KEY_PRO_TIMES: self.lamp.pro_times,
                FACEBD_KEY_PRO_LEVELS: self.lamp.pro_levels,
                FACEBD_KEY_EFFECT_SCHEDULE: self.lamp.effect_schedule,
            }
            asyncio.get_running_loop().call_soon(self.notify, part2)
            return bytearray(protocol.cbor_encode(part1))
        return bytearray(protocol.cbor_encode(self.lamp.full_status()))

    async def write_gatt_char(self, char: FakeChar, data: bytes, response: bool = False) -> None:
        if not self.is_connected:
            raise BleakError("Not connected")
        assert char.uuid.lower() == FACEBD_WRITE
        self.lamp.writes.append(bytes(data))
        self._buffer += bytes(data)
        raw = self._buffer
        try:
            values, end = protocol.cbor_decode(raw, 0)
        except ProtocolError:
            return  # more MTU chunks follow
        self._buffer = b""
        assert isinstance(values, dict) and end == len(raw)
        echo = self.lamp.apply(values)
        if echo and self.lamp.notify_on_write and not self.lamp.silent:
            self.notify(echo)

    def notify(self, values: dict[int, Any]) -> None:
        frame = protocol.cbor_encode(values)
        cb = self._notifies.get(FACEBD_STATE)
        assert cb is not None
        for offset in range(0, len(frame), 20):
            cb(None, bytearray(frame[offset : offset + 20]))

    def drop(self) -> None:
        self.is_connected = False
        self.lamp.client = None
        self._cb(self)

    async def disconnect(self) -> None:
        if self.is_connected:
            self.drop()


class FakeFacebdLamp:
    """Simulated AquaSky 3.0 (product 532, model 16641) over FACEBD."""

    def __init__(self) -> None:
        self.mode = 0
        self.power = True
        self.channels = [10, 20, 30, 80]  # Red, Green, Blue, White
        self.effect = 0
        self.firmware: int | str = "1.0.5"
        self.sunrise = [420, 480]  # 07:00 -> 08:00 (60 min ramp)
        self.sunset = [1020, 1080]  # 17:00 -> 18:00 (60 min ramp)
        self.sleep = 1320  # 22:00
        self.day = bytes((25, 25, 50, 100))
        self.night = bytes((0, 0, 5, 0))
        self.presets: dict[int, bytes] = {
            105: bytes((100, 100, 100, 100)),
            106: bytes((0, 0, 35, 0)),
            107: bytes((80, 60, 20, 70)),
            108: bytes((50, 80, 90, 60)),
        }
        self.pro_count = 4
        self.pro_times = [540, 600, 1200, 1320] + [0] * 8  # real firmware pads key 121 to 12 slots
        self.pro_levels = bytes((0, 0, 0, 0, 20, 40, 60, 100, 10, 0, 30, 0, 0, 0, 0, 0)) + bytes(32)  # 48 bytes
        # Mon-Fri 12:00-12:30 Lightning (code 2 on AquaSky 3.0)
        self.effect_schedule = bytes((0x80 | 0b0111110, 12, 0, 12, 30, 2)) + bytes(36)
        self.via = "02:00:00:00:00:A1"
        self.via_name = "esp32-bluetooth-proxy-0000a1"
        self.in_range = True
        self.without_facebd = False
        self.uppercase_uuids = False
        self.write_with_response = False
        self.fail_extra_notify = False
        self.read_fails = False
        self.split_status = False
        self.notify_on_write = True
        self.silent = False
        self.late = 0
        self.stale_reads = 0
        self.stale_status: dict[int, Any] | None = None
        self.ignore = 0
        self.client: FakeFacebdClient | None = None
        self.connects = 0
        self.writes: list[bytes] = []
        self.commands: list[dict[int, Any]] = []
        self.clock_ms: list[int] = []
        self.tz_offsets: list[int] = []

    def full_status(self) -> dict[int, Any]:
        return {
            FACEBD_KEY_FIRMWARE: self.firmware,
            FACEBD_KEY_MODE: self.mode,
            FACEBD_KEY_POWER: self.power,
            FACEBD_KEY_EFFECT: self.effect,
            **dict(zip(FACEBD_KEY_CHANNELS, self.channels, strict=True)),
            FACEBD_KEY_SUNRISE: self.sunrise,
            FACEBD_KEY_SUNSET: self.sunset,
            FACEBD_KEY_SLEEP: self.sleep,
            FACEBD_KEY_DAY_LEVELS: self.day,
            FACEBD_KEY_NIGHT_LEVELS: self.night,
            **self.presets,
            FACEBD_KEY_PRO_COUNT: self.pro_count,
            FACEBD_KEY_PRO_TIMES: self.pro_times,
            FACEBD_KEY_PRO_LEVELS: self.pro_levels,
            FACEBD_KEY_EFFECT_SCHEDULE: self.effect_schedule,
        }

    def apply(self, values: dict[int, Any]) -> dict[int, Any]:
        self.commands.append(values)
        if FACEBD_KEY_CLOCK_MS in values:
            self.clock_ms.append(values[FACEBD_KEY_CLOCK_MS])
            return {}
        if FACEBD_KEY_TZ_OFFSET in values:
            self.tz_offsets.append(values[FACEBD_KEY_TZ_OFFSET])
            return {}
        if self.ignore:
            self.ignore -= 1
            return {}
        if FACEBD_KEY_MODE in values:
            self.mode = values[FACEBD_KEY_MODE]
        if FACEBD_KEY_POWER in values:
            self.power = values[FACEBD_KEY_POWER]
        for i, key in enumerate(FACEBD_KEY_CHANNELS):
            if key in values:
                self.channels[i] = values[key]
        if FACEBD_KEY_EFFECT in values:
            self.effect = values[FACEBD_KEY_EFFECT]
        if FACEBD_KEY_SUNRISE in values:
            self.sunrise = list(values[FACEBD_KEY_SUNRISE])
        if FACEBD_KEY_SUNSET in values:
            self.sunset = list(values[FACEBD_KEY_SUNSET])
        if FACEBD_KEY_SLEEP in values:
            self.sleep = values[FACEBD_KEY_SLEEP]
        if FACEBD_KEY_DAY_LEVELS in values:
            self.day = bytes(values[FACEBD_KEY_DAY_LEVELS])
        if FACEBD_KEY_NIGHT_LEVELS in values:
            self.night = bytes(values[FACEBD_KEY_NIGHT_LEVELS])
        if FACEBD_KEY_PRO_COUNT in values:
            self.pro_count = values[FACEBD_KEY_PRO_COUNT]
        if FACEBD_KEY_PRO_TIMES in values:
            times = list(values[FACEBD_KEY_PRO_TIMES])
            self.pro_times = times + [0] * (12 - len(times))
        if FACEBD_KEY_PRO_LEVELS in values:
            levels = bytes(values[FACEBD_KEY_PRO_LEVELS])
            self.pro_levels = levels + bytes(48 - len(levels))
        if FACEBD_KEY_EFFECT_SCHEDULE in values:
            self.effect_schedule = values[FACEBD_KEY_EFFECT_SCHEDULE]
        return {k: v for k, v in values.items() if k != protocol.KEY_FIND}

    async def connect(
        self, _cls: Any, device: BLEDevice, name: str, disconnected_callback: Any, **kw: Any
    ) -> FakeFacebdClient:
        self.connects += 1
        self.client = FakeFacebdClient(self, disconnected_callback)
        return self.client


@pytest.fixture
def facebd_lamp():
    fake = FakeFacebdLamp()
    device = BLEDevice(MAC, "AquaSky3.0_000001", {"source": "02:00:00:00:00:A1"})
    with (
        patch("custom_components.fluvalble.ble.establish_connection", side_effect=fake.connect),
        patch(
            "custom_components.fluvalble.ble.FluvalLink._device",
            side_effect=lambda: device if fake.in_range else None,
            autospec=False,
        ),
    ):
        yield fake


def aquasky_entry(product_id: int | None = 532, **options: Any) -> MockConfigEntry:
    data: dict[str, Any] = {
        "mac": MAC,
        "model": "Fluval Aquasky 3.0 LED",
        "manufacturer_data": {"65535": AQUASKY_AD},
        "service_uuids": [FACEBD_SERVICE],
        "service_data": {},
    }
    if product_id is not None:
        data["product_id"] = product_id
    return MockConfigEntry(
        domain=DOMAIN,
        title="AquaSky",
        version=2,
        minor_version=2,
        unique_id=MAC.lower(),
        data=data,
        options={"keep_connected": True, **options},
    )


@pytest.fixture
async def aquasky(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    entry = aquasky_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    yield entry
    if entry.state.recoverable:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


# --- Protocol unit tests --------------------------------------------------------------------------------------


def test_facebd_commands_and_clock():
    assert FACEBD_PROTOCOL.encode_command({FACEBD_KEY_POWER: True}) == protocol.cbor_encode({104: True})
    assert FACEBD_PROTOCOL.encode_command({FACEBD_KEY_MODE: 2}) == protocol.cbor_encode({103: 2})
    assert FACEBD_PROTOCOL.encode_command({protocol.KEY_FIND: "find"}) == protocol.cbor_encode({52: "find"})
    assert FACEBD_PROTOCOL.channel_values((10, 20, 30, 40)) == {110: 10, 111: 20, 112: 30, 113: 40}
    with pytest.raises(ProtocolError):
        protocol.facebd_command({})

    est = timezone(timedelta(hours=-5))
    moment = datetime(2026, 7, 19, 12, 30, 0, tzinfo=est)
    clock_pkt, tz_pkt = FACEBD_PROTOCOL.clock_packets(moment)
    assert protocol.cbor_decode(clock_pkt)[0] == {FACEBD_KEY_CLOCK_MS: int(moment.timestamp() * 1000)}
    assert protocol.cbor_decode(tz_pkt)[0] == {FACEBD_KEY_TZ_OFFSET: -300}
    # Naive datetime → offset 0
    _, tz_naive = FACEBD_PROTOCOL.clock_packets(datetime(2026, 7, 19, 12, 30, 0))  # noqa: DTZ001
    assert protocol.cbor_decode(tz_naive)[0] == {FACEBD_KEY_TZ_OFFSET: 0}


def test_facebd_hardware_capture_and_assembler():
    # Real hardware capture from AquaSky 3.0 facebd02 (from MrMooreUK/fluvalble).
    captured = bytes.fromhex("a6 18 66 1b 00 00 01 9f 43 b3 19 af 18 6d 00 18 71 0a 18 70 0a 18 6f 00 18 6e 00")
    asm = FrameAssembler(framed=False)
    assert asm.feed(captured[:15]) is None
    decoded = asm.feed(captured[15:])
    assert decoded == {102: 1783547238831, 109: 0, 110: 0, 111: 0, 112: 10, 113: 10}
    # Complete packet replaces an incomplete partial frame; non-map is rejected.
    assert asm.feed(captured[:10]) is None
    assert asm.feed(protocol.cbor_encode({104: True})) == {104: True}
    assert asm.feed(b"\x01") is None
    assert asm.feed(b"") is None


def test_facebd_state_merge_auto_pro_and_errors():
    s = LampState().merge({100: "2.1.0", 103: 0, 104: True}, FACEBD_PROTOCOL)
    assert not s.complete and s.firmware == "2.1.0" and s.mode == "manual" and s.power is True
    s = s.merge({110: 10, 111: 20, 112: 30, 113: 40, 109: 11}, FACEBD_PROTOCOL)
    assert s.complete and s.channels == (10, 20, 30, 40) and s.effect == 11
    s = s.merge({110: 55}, FACEBD_PROTOCOL)
    assert s.channels == (55, 20, 30, 40)

    # Auto schedule with midnight wrap and disabled sleep (0xFFFF)
    auto = protocol.decode_facebd_auto(
        {
            114: [420, 480],
            115: [1380, 60],  # 23:00 -> 01:00 = 120 min ramp across midnight
            116: 0xFFFF,
            117: bytes((10, 20, 30, 100)),
            118: bytes((0, 0, 5, 0)),
        }
    )
    assert auto is not None
    assert auto.as_dict(AQUASKY_PRODUCT.channels) == {
        "sunrise": "07:00",
        "sunrise_ramp_min": 60,
        "sunset": "01:00",
        "sunset_ramp_min": 120,
        "sleep": None,
        "day": {"red": 10, "green": 20, "blue": 30, "white": 100},
        "night": {"red": 0, "green": 0, "blue": 5, "white": 0},
    }
    # Valid sleep minute
    auto_sleep = protocol.decode_facebd_auto(
        {114: [420, 480], 115: [1020, 1080], 116: 1320, 117: bytes(4), 118: bytes(4)}
    )
    assert auto_sleep is not None and auto_sleep.sleep == 1320

    # Invalid auto payloads
    for bad in (
        {114: [420], 115: [1020, 1080], 116: 0xFFFF, 117: bytes(4), 118: bytes(4)},
        {114: [True, 480], 115: [1020, 1080], 116: 0xFFFF, 117: bytes(4), 118: bytes(4)},
        {114: [420, 800], 115: [1020, 1080], 116: 0xFFFF, 117: bytes(4), 118: bytes(4)},  # ramp > 240
        {114: [420, 480], 115: [1020, 1080], 116: True, 117: bytes(4), 118: bytes(4)},
        {114: [420, 480], 115: [1020, 1080], 116: 2000, 117: bytes(4), 118: bytes(4)},
        {114: [420, 480], 115: [1020, 1080], 116: 0xFFFF, 117: bytes((101, 0, 0, 0)), 118: bytes(4)},
    ):
        assert protocol.decode_facebd_auto(bad) is None

    # Pro schedule round-trip & validation
    pts = [ProPoint(600, (10, 20, 30, 40)), ProPoint(480, (0, 0, 0, 0))]
    encoded = FACEBD_PROTOCOL.encode_pro(pts)
    assert encoded == {120: 2, 121: [480, 600], 122: bytes((0, 0, 0, 0, 10, 20, 30, 40))}
    assert FACEBD_PROTOCOL.decode_pro(encoded) == (ProPoint(480, (0, 0, 0, 0)), ProPoint(600, (10, 20, 30, 40)))
    # Padded 12-slot firmware readback (as sent by real AquaSky 3.0 firmware v5)
    padded = {
        120: 2,
        121: [480, 600, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        122: bytes((0, 0, 0, 0, 10, 20, 30, 40)) + bytes(40),
    }
    assert FACEBD_PROTOCOL.decode_pro(padded) == (ProPoint(480, (0, 0, 0, 0)), ProPoint(600, (10, 20, 30, 40)))
    assert FACEBD_PROTOCOL.decode_pro({120: 0, 121: [0] * 12, 122: bytes(48)}) == ()

    with pytest.raises(ProtocolError):
        FACEBD_PROTOCOL.encode_pro([ProPoint(480, (1, 2, 3, 4, 5))])  # wrong channel count
    for bad_pro in (
        {120: True, 121: [0], 122: bytes(4)},
        {120: 13, 121: list(range(13)), 122: bytes(52)},
        {120: 1, 121: [1440], 122: bytes(4)},
        {120: 1, 121: [True], 122: bytes(4)},
        {120: 1, 121: [600], 122: bytes((101, 0, 0, 0))},
        {120: 1, 121: [600], 122: bytes(3)},
    ):
        assert FACEBD_PROTOCOL.decode_pro(bad_pro) is None

    # Effect names for AquaSky 3.0
    assert EffectWindow(720, 750, 9, (0,)).as_dict(FACEBD_EFFECT_NAMES)["effect"] == "full_moon"


def test_aquasky_rgbw_colour_mapping():
    # Neutral white uses the dedicated White LED (channel 4), never washing out R/G/B.
    assert color.rgb_to_levels((255, 255, 255), 255, AQUASKY_XYZ, rgbw=True) == (0, 0, 0, 100)
    assert color.rgb_to_levels((255, 255, 250), 128, AQUASKY_XYZ, rgbw=True) == (0, 0, 0, 50)
    assert color.rgb_to_levels((0, 0, 0), 255, AQUASKY_XYZ, rgbw=True) == (0, 0, 0, 0)
    # Chromatic requests fit only R, G, B and keep White at 0 (even for pale mauve).
    magenta = color.rgb_to_levels((255, 0, 255), 255, AQUASKY_XYZ, rgbw=True)
    assert len(magenta) == 4 and magenta[3] == 0 and magenta[0] > 80 and magenta[2] > 80
    mauve = color.rgb_to_levels((215, 150, 255), 255, AQUASKY_XYZ, rgbw=True)
    assert len(mauve) == 4 and mauve[3] == 0 and max(mauve) == 100
    # Reverse display path: white-only reports pure white; all-zero reports black.
    assert color.levels_to_rgb((0, 0, 0, 60), AQUASKY_XYZ, rgbw=True) == (255, 255, 255)
    assert color.levels_to_rgb((0, 0, 0, 0), AQUASKY_XYZ, rgbw=True) == (0, 0, 0)
    assert color.levels_to_rgb((100, 0, 0, 0), AQUASKY_XYZ, rgbw=True)[0] == 255


# --- Discovery & config flow ----------------------------------------------------------------------------------


async def test_discovery_aquasky3_by_product_id(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=aquasky_adv())
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "bluetooth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["product_id"] == 532 and result["data"]["model"] == "Fluval Aquasky 3.0 LED"
    await hass.async_block_till_done()


async def test_discovery_aquasky3_by_facebd_service_uuid(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    adv = aquasky_adv(manufacturer={}, service_uuids=[FACEBD_SERVICE])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=adv)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["product_id"] == 532 and result["data"]["model"] == "Fluval Aquasky 3.0 LED"
    await hass.async_block_till_done()
    assert has_facebd_service([], {FACEBD_SERVICE: b"\x01"})


async def test_detect_aquasky_from_service_uuids_without_product_id(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    entry = aquasky_entry(product_id=None)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.product is PRODUCTS[532]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_detect_aquasky_from_live_facebd_advertisement(
    hass: HomeAssistant, facebd_lamp: FakeFacebdLamp, monkeypatch: pytest.MonkeyPatch
):
    found = aquasky_adv(manufacturer={}, service_uuids=[FACEBD_SERVICE])
    monkeypatch.setattr(
        "custom_components.fluvalble.coordinator.bluetooth.async_last_service_info", lambda *a, **k: found
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="AquaSky",
        version=2,
        minor_version=2,
        unique_id=MAC.lower(),
        data={"mac": MAC},
        options={"keep_connected": True},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.product is PRODUCTS[532]
    await hass.config_entries.async_unload(entry.entry_id)


# --- Full integration against FakeFacebdLamp ------------------------------------------------------------------


async def test_aquasky_entities_and_diagnostics(
    hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp
):
    reg = er.async_get(hass)
    names = ("red", "green", "blue", "white")
    for index, name in enumerate(names, start=1):
        entity_id = reg.async_get_entity_id("number", DOMAIN, f"{UID}_channel_{index}")
        assert entity_id == f"number.aquasky_{name}"
        assert hass.states.get(entity_id).state == str(facebd_lamp.channels[index - 1])
    assert reg.async_get_entity_id("number", DOMAIN, f"{UID}_channel_5") is None
    assert hass.states.get("number.aquasky_red").attributes["friendly_name"] == "AquaSky Rot"
    assert hass.states.get("number.aquasky_white").attributes["friendly_name"] == "AquaSky Weiß"

    light = hass.states.get("light.aquasky_light")
    assert light is not None and light.state == STATE_ON
    assert light.attributes["channels"] == {"red": 10, "green": 20, "blue": 30, "white": 80}
    assert light.attributes["effect_list"] == ["off", *FACEBD_EFFECTS]
    assert hass.states.get("sensor.aquasky_timed_effects").attributes["windows"][0]["effect"] == "lightning"

    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, MAC), aquasky.entry_id)
    assert device is not None and device.model == "Fluval Aquasky 3.0 LED" and device.sw_version == "1.0.5"
    # Clock ms + timezone offset synced on connect
    assert len(facebd_lamp.clock_ms) >= 1 and len(facebd_lamp.tz_offsets) >= 1

    diag = await async_get_config_entry_diagnostics(hass, aquasky)
    assert diag["product"] == {
        "id": 532,
        "model": "Fluval Aquasky 3.0 LED",
        "protocol": "facebd",
        "channels": ["red", "green", "blue", "white"],
    }


async def test_aquasky_commands_effects_and_programs(
    hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp
):
    # Set channels via service and reject unknown channel
    await hass.services.async_call(
        DOMAIN, "set_channels", {"entity_id": "light.aquasky_light", "white": 90, "red": 5}, blocking=True
    )
    assert facebd_lamp.channels == [5, 20, 30, 90]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "set_channels", {"entity_id": "light.aquasky_light", "pink": 10}, blocking=True
        )

    # Number slider
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.aquasky_green", "value": 45}, blocking=True
    )
    assert facebd_lamp.channels == [5, 45, 30, 90]

    # Neutral RGB → White channel only; chromatic RGB → R/G/B only with White = 0
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.aquasky_light", "rgb_color": [255, 255, 255], "brightness": 255},
        blocking=True,
    )
    assert facebd_lamp.channels == [0, 0, 0, 100]
    assert hass.states.get("light.aquasky_light").attributes["rgb_color"] == (255, 255, 255)

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.aquasky_light", "rgb_color": [255, 0, 255], "brightness": 255},
        blocking=True,
    )
    assert facebd_lamp.channels[3] == 0 and facebd_lamp.channels[0] > 80 and facebd_lamp.channels[2] > 80

    # All 11 effects (by translation key and legacy display name)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.aquasky_light", "effect": "full_moon"}, blocking=True
    )
    assert facebd_lamp.effect == 9 and hass.states.get("light.aquasky_light").attributes["effect"] == "full_moon"

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.aquasky_light", "effect": "Thunderstorm"}, blocking=True
    )
    assert facebd_lamp.effect == 1 and hass.states.get("light.aquasky_light").attributes["effect"] == "thunderstorm"

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.aquasky_light", "effect": "off"}, blocking=True
    )
    assert facebd_lamp.effect == 0

    # Identify + sync clock
    await hass.services.async_call("button", "press", {"entity_id": "button.aquasky_identify"}, blocking=True)
    assert {protocol.KEY_FIND: "find"} in facebd_lamp.commands
    prev_clocks = len(facebd_lamp.clock_ms)
    await hass.services.async_call("button", "press", {"entity_id": "button.aquasky_sync_clock"}, blocking=True)
    assert len(facebd_lamp.clock_ms) == prev_clocks + 1

    # Pro program write + read back via get_programs
    await hass.services.async_call(
        DOMAIN,
        "set_pro_program",
        {
            "entity_id": "light.aquasky_light",
            "points": [
                {"time": "08:00", "blue": 10},
                {"time": "12:00", "red": 30, "green": 40, "blue": 50, "white": 100},
                {"time": "21:00"},
            ],
            "activate": True,
        },
        blocking=True,
    )
    assert facebd_lamp.mode == 2
    assert facebd_lamp.pro_count == 3 and facebd_lamp.pro_times[:3] == [480, 720, 1260]
    assert len(facebd_lamp.pro_times) == 12 and len(facebd_lamp.pro_levels) == 48
    programs = await hass.services.async_call(
        DOMAIN, "get_programs", {"entity_id": "light.aquasky_light"}, blocking=True, return_response=True
    )
    res = programs["light.aquasky_light"]
    assert res["mode"] == "professional"
    assert res["professional"] == [
        {"time": "08:00", "red": 0, "green": 0, "blue": 10, "white": 0},
        {"time": "12:00", "red": 30, "green": 40, "blue": 50, "white": 100},
        {"time": "21:00", "red": 0, "green": 0, "blue": 0, "white": 0},
    ]
    assert set(res["auto"]["day"]) == {"red", "green", "blue", "white"}

    # Timed effects (AquaSky-specific effect full_moon = 9)
    await hass.services.async_call(
        DOMAIN,
        "set_timed_effects",
        {
            "entity_id": "light.aquasky_light",
            "windows": [{"start": "21:00", "end": "21:30", "effect": "full_moon", "weekdays": ["fri"]}],
        },
        blocking=True,
    )
    assert hass.states.get("sensor.aquasky_timed_effects").attributes["windows"] == [
        {"start": "21:00", "end": "21:30", "effect": "full_moon", "weekdays": [4], "enabled": True}
    ]


async def test_aquasky_profiles_and_options(hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp):
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_mode", "option": "professional"}, blocking=True
    )
    await hass.services.async_call("button", "press", {"entity_id": "button.aquasky_save_profile"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("select.aquasky_profile").state == "Profil 1"
    saved = profiles.load(aquasky.options, channel_count=4)
    assert len(saved) == 1 and len(saved[0].points) == 4 and len(saved[0].points[0].levels) == 4

    # Rename in options flow (verifies 4-channel profile loading in FluvalOptionsFlow)
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "profiles"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"profiles": "Profil 1"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"name": "Daylight", "delete": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get("select.aquasky_profile").state == "Daylight"

    # Switch to manual, then apply profile back
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_mode", "option": "manual"}, blocking=True
    )
    assert hass.states.get("select.aquasky_profile").state == STATE_UNKNOWN
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_profile", "option": "Daylight"}, blocking=True
    )
    assert facebd_lamp.mode == 2 and hass.states.get("select.aquasky_profile").state == "Daylight"


async def test_aquasky_weather_effects_use_facebd_codes(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    hass.states.async_set("weather.home", "sunny")
    entry = aquasky_entry(weather_entity="weather.home")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    c = entry.runtime_data
    c.set_weather_fx(mode="storm_clouds", minutes=5)
    hass.states.async_set("weather.home", "lightning")
    await hass.async_block_till_done()
    assert facebd_lamp.effect == 2  # Lightning on AquaSky 3.0 (not 1!)
    assert c.weather_effect() == 2
    hass.states.async_set("weather.home", "cloudy")
    assert c.weather_effect() == 7  # Partly cloudy on AquaSky 3.0 (not 3!)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_aquasky_split_status_uppercase_uuids_and_retry(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    facebd_lamp.split_status = True
    facebd_lamp.uppercase_uuids = True
    facebd_lamp.write_with_response = True
    facebd_lamp.fail_extra_notify = True
    entry = aquasky_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.aquasky_light").state == STATE_ON
    # Simulate slow command response (late read → patient retry succeeds)
    facebd_lamp.notify_on_write = False
    facebd_lamp.late = 1
    await hass.services.async_call("light", "turn_off", {"entity_id": "light.aquasky_light"}, blocking=True)
    assert facebd_lamp.power is False and hass.states.get("light.aquasky_light").state == STATE_OFF
    await hass.config_entries.async_unload(entry.entry_id)


async def test_aquasky_turn_on_default_blue_and_fade_off(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    facebd_lamp.channels = [0, 0, 0, 0]
    facebd_lamp.power = False
    entry = aquasky_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.aquasky_light"}, blocking=True)
    assert facebd_lamp.channels == [0, 0, 20, 0] and facebd_lamp.power is True
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": "light.aquasky_light", "transition": 1}, blocking=True
    )
    assert facebd_lamp.channels == [0, 0, 0, 0] and facebd_lamp.power is False
    await hass.config_entries.async_unload(entry.entry_id)


async def test_aquasky_missing_service_and_timeout(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    facebd_lamp.without_facebd = True
    entry = aquasky_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "FACEBD" in (entry.runtime_data.link.last_error or "")
    await hass.config_entries.async_unload(entry.entry_id)

    facebd_lamp.without_facebd = False
    facebd_lamp.silent = True
    entry2 = aquasky_entry()
    entry2.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry2.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await entry2.runtime_data.async_set_power(False)
    await hass.config_entries.async_unload(entry2.entry_id)


async def test_reef_rejects_aquasky_only_timed_effect(hass: HomeAssistant, setup):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "set_timed_effects",
            {
                "entity_id": "light.reefnano4_0_000001_light",
                "windows": [{"start": "21:00", "end": "21:30", "effect": "full_moon"}],
            },
            blocking=True,
        )


async def test_facebd_edge_cases(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    """Cover characteristic property filtering, disconnected status read, and fallback channel count."""
    from custom_components.fluvalble import ble

    # Characteristic property filtering in _find_characteristics
    chars = {
        FACEBD_WRITE: FakeChar(FACEBD_WRITE, ["read"]),  # not writable
        FACEBD_STATE: FakeChar(FACEBD_STATE, ["write"]),  # not notify/read
    }
    fake_services = type(
        "Services",
        (),
        {
            "get_characteristic": lambda _self, u: chars.get(u),
            "__iter__": lambda _self: iter([]),
        },
    )()
    fake_client: Any = type("Client", (), {"services": fake_services})()
    assert ble._find_characteristics(fake_client, (FACEBD_WRITE,), require_write=True) == []
    assert ble._find_characteristics(fake_client, (FACEBD_STATE,), require_notify=True) == []
    assert ble._find_characteristics(fake_client, (FACEBD_STATE,), require_read=True) == []

    # Disconnected _facebd_status raises ConnectFailed
    link = ble.FluvalLink(hass, MAC, "AquaSky", lambda _: None, lambda: None, proto=FACEBD_PROTOCOL)
    with pytest.raises(ble.ConnectFailed):
        await link._facebd_status(reset=True)

    # Degenerate zero RGBW spectrum returns all zeros
    zero_xyz = ((0.0, 0.0, 0.0),) * 4
    assert color.rgb_to_levels((255, 0, 0), 255, zero_xyz, rgbw=True) == (0, 0, 0, 0)

    # Options flow _channel_count for entries without product_id (with and without FACEBD service)
    entry_no_pid = aquasky_entry(product_id=None, profiles=[{"name": "P1", "points": [[600, 10, 20, 30, 40]]}])
    entry_no_pid.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry_no_pid.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.options.async_init(entry_no_pid.entry_id)
    assert result["type"] is FlowResultType.MENU
    await hass.config_entries.async_unload(entry_no_pid.entry_id)
    await hass.async_block_till_done()

    entry_default = MockConfigEntry(
        domain=DOMAIN,
        title="Default",
        version=2,
        minor_version=2,
        unique_id="02:00:00:00:00:09",
        data={"mac": "02:00:00:00:00:09"},
        options={"keep_connected": True},
    )
    entry_default.add_to_hass(hass)
    flow = await hass.config_entries.options.async_init(entry_default.entry_id)
    assert flow["type"] is FlowResultType.FORM and flow["step_id"] == "settings"


async def test_facebd_stale_readback_waits_for_thunderstorm_and_refusal(
    hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp
):
    """After a write, stale facebd02 reads with the old value must not terminate confirmation prematurely."""
    facebd_lamp.notify_on_write = False
    facebd_lamp.stale_status = facebd_lamp.full_status()  # still has effect=0
    facebd_lamp.stale_reads = 2  # first 2 reads return stale effect=0, 3rd returns effect=1
    with patch("custom_components.fluvalble.ble.FACEBD_POST_WRITE_DELAY", 0.005):
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": "light.aquasky_light", "effect": "thunderstorm"}, blocking=True
        )
    assert facebd_lamp.effect == 1 and hass.states.get("light.aquasky_light").attributes["effect"] == "thunderstorm"
    assert facebd_lamp.stale_reads == 0

    # When the lamp genuinely refuses a command (keeps reporting the old value), coordinator reports not_confirmed.
    facebd_lamp.ignore = 2
    with pytest.raises(HomeAssistantError, match="did not take the command"):
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": "light.aquasky_light", "effect": "full_moon"}, blocking=True
        )
    assert facebd_lamp.effect == 1


async def test_aquasky_native_rgbw_color_mode(
    hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp
):
    """RGBW lamps expose native ColorMode.RGBW with White slider while Reef/Plant remain ColorMode.RGB."""
    assert light_mod.scaled((0, 0, 0, 0), 128) == (0, 0, 0, 0)
    assert light_mod.levels_to_rgbw((0, 0, 0, 0)) == (0, 0, 0, 0)
    assert light_mod.rgbw_to_levels((0, 0, 0, 0), 255) == (0, 0, 0, 0)

    light = hass.states.get("light.aquasky_light")
    assert light is not None
    assert light.attributes["supported_color_modes"] == ["rgbw"]
    assert light.attributes["color_mode"] == "rgbw"
    assert light.attributes["rgbw_color"] == (32, 64, 96, 255)

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.aquasky_light", "rgbw_color": [255, 128, 0, 255], "brightness": 255},
        blocking=True,
    )
    assert facebd_lamp.channels == [100, 50, 0, 100]
    assert hass.states.get("light.aquasky_light").attributes["rgbw_color"] == (255, 128, 0, 255)

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.aquasky_light", "effect": "thunderstorm"}, blocking=True
    )
    fx_light = hass.states.get("light.aquasky_light")
    assert fx_light.attributes["color_mode"] == "onoff"
    ent = light_mod.FluvalLight(aquasky.runtime_data, "light", "light")
    assert ent.brightness is None and ent.rgbw_color is None and ent.rgb_color is None


# --- Model-gated colour presets, effect selector, set_auto_program, save_profile ------------------------------


def test_presets_store_and_auto_protocol_validation():
    """Unit tests for presets.py store and WireProtocol.encode_auto / encode_pro edge cases."""
    good = {"name": " Tank Day ", "levels": [30, 40, 20, 80]}
    raw = [
        good,
        {"name": "Tank Day", "levels": [1, 2, 3, 4]},
        {"name": "   ", "levels": [1, 2, 3, 4]},
        {"name": "x" * (PROFILE_NAME_MAX + 1), "levels": [1, 2, 3, 4]},
        {"name": "Short", "levels": [1, 2, 3]},
        {"name": "Bool", "levels": [True, 0, 0, 0]},
        {"name": "High", "levels": [101, 0, 0, 0]},
        {"name": "BadType", "levels": "1/2/3/4"},
        "not-a-dict",
    ]
    loaded = preset_store.load({"color_presets": raw}, 4)
    assert loaded == [preset_store.ColorPreset("Tank Day", (30, 40, 20, 80))]
    assert preset_store.describe(loaded[0]) == "30/40/20/80"
    assert len(preset_store.unreadable({"color_presets": raw}, 4)) == len(raw) - 1
    dumped = preset_store.dump(loaded, {"color_presets": raw}, 4)
    assert dumped[0] == {"name": "Tank Day", "levels": [30, 40, 20, 80]} and len(dumped) == len(raw)
    assert preset_store.load({"color_presets": "nope"}, 4) == []
    assert preset_store.unreadable({}, 4) == []

    st = LampState().merge(
        {
            FACEBD_KEY_PRESETS[0]: bytes((10, 20, 30, 40)),
            FACEBD_KEY_PRESETS[1]: bytes((101, 0, 0, 0)),
            FACEBD_KEY_PRESETS[2]: bytes((1, 2, 3)),
        },
        FACEBD_PROTOCOL,
    )
    assert st.presets == {1: (10, 20, 30, 40)}

    auto_facebd = AutoProgram(420, 45, 1140, 30, 1320, (30, 35, 20, 75), (0, 0, 5, 0))
    assert FACEBD_PROTOCOL.decode_auto(FACEBD_PROTOCOL.encode_auto(auto_facebd)) == auto_facebd
    auto_no_sleep = AutoProgram(420, 45, 1140, 30, None, (30, 35, 20, 75), (0, 0, 5, 0))
    assert FACEBD_PROTOCOL.decode_auto(FACEBD_PROTOCOL.encode_auto(auto_no_sleep)) == auto_no_sleep

    auto_spp = AutoProgram(420, 45, 1140, 30, 1320, (20, 50, 80, 40, 30), (0, 0, 5, 0, 0))
    with pytest.raises(ProtocolError):
        SPP_PROTOCOL.encode_auto(auto_spp)

    for bad_auto in (
        AutoProgram(1440, 30, 1080, 30, None, (0, 0, 0, 0), (0, 0, 0, 0)),
        AutoProgram(420, 241, 1080, 30, None, (0, 0, 0, 0), (0, 0, 0, 0)),
        AutoProgram(420, 30, 1080, 30, 1440, (0, 0, 0, 0), (0, 0, 0, 0)),
        AutoProgram(420, 30, 1080, 30, None, (0, 0, 0), (0, 0, 0, 0)),
    ):
        with pytest.raises(ProtocolError):
            FACEBD_PROTOCOL.encode_auto(bad_auto)
    with pytest.raises(ProtocolError):
        FACEBD_PROTOCOL.encode_pro([])


async def test_aquasky_presets_builtin_onboard_and_custom(
    hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp
):
    """Test built-in RGBW presets, onboard Lamp P1-P4, fluvalble.save_preset, and Options preset management."""
    preset_entity = "select.aquasky_preset"
    state = hass.states.get(preset_entity)
    assert state is not None
    options = state.attributes["options"]
    for name in AQUASKY_PRESETS:
        assert name in options
    for slot in range(1, 5):
        assert f"Lamp P{slot}" in options
    assert state.state == STATE_UNKNOWN

    diag = await async_get_config_entry_diagnostics(hass, aquasky)
    assert diag["state"]["presets"] == {
        "P1": [100, 100, 100, 100],
        "P2": [0, 0, 35, 0],
        "P3": [80, 60, 20, 70],
        "P4": [50, 80, 90, 60],
    }

    await hass.services.async_call(
        "select", "select_option", {"entity_id": preset_entity, "option": "Balanced Community"}, blocking=True
    )
    assert facebd_lamp.channels == list(AQUASKY_PRESETS["Balanced Community"])
    assert hass.states.get(preset_entity).state == "Balanced Community"

    await hass.services.async_call(
        "select", "select_option", {"entity_id": preset_entity, "option": "Lamp P2"}, blocking=True
    )
    assert facebd_lamp.channels == [0, 0, 35, 0]
    assert hass.states.get(preset_entity).state == "Lamp P2"

    with pytest.raises(HomeAssistantError, match="no colour preset"):
        await aquasky.runtime_data.async_apply_preset("No Such Preset")

    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_effect", "option": "thunderstorm"}, blocking=True
    )
    assert hass.states.get(preset_entity).state == STATE_UNKNOWN
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_effect", "option": "off"}, blocking=True
    )
    assert hass.states.get(preset_entity).state == "Lamp P2"

    await hass.services.async_call(
        DOMAIN,
        "set_channels",
        {"entity_id": "light.aquasky_light", "red": 45, "green": 30, "blue": 15, "white": 70},
        blocking=True,
    )
    connects, coordinator = facebd_lamp.connects, aquasky.runtime_data
    await hass.services.async_call(
        DOMAIN, "save_preset", {"entity_id": "light.aquasky_light", "name": "  Feeding Glow  "}, blocking=True
    )
    await hass.async_block_till_done()
    assert aquasky.runtime_data is coordinator and facebd_lamp.connects == connects
    assert hass.states.get(preset_entity).state == "Feeding Glow"

    for bad_name in ("   ", "x" * (PROFILE_NAME_MAX + 1), "Balanced Community", "Lamp P1", "Feeding Glow"):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN, "save_preset", {"entity_id": "light.aquasky_light", "name": bad_name}, blocking=True
            )

    # Options flow: rename & delete custom preset + error cases
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["settings", "presets_menu"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["save_preset", "presets"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"color_presets": "Feeding Glow"})
    flow = result["flow_id"]
    assert (await hass.config_entries.options.async_configure(flow, {"name": "   ", "delete": False}))["errors"] == {
        "name": "name_empty"
    }
    assert (
        await hass.config_entries.options.async_configure(flow, {"name": "x" * (PROFILE_NAME_MAX + 1), "delete": False})
    )["errors"] == {"name": "name_too_long"}
    assert (await hass.config_entries.options.async_configure(flow, {"name": "Lamp P1", "delete": False}))[
        "errors"
    ] == {"name": "preset_name_taken"}
    result = await hass.config_entries.options.async_configure(flow, {"name": "Evening Warm", "delete": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get(preset_entity).state == "Evening Warm"

    # Settings step preserves color_presets
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"keep_connected": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "Evening Warm" in hass.states.get(preset_entity).attributes["options"]

    # Delete via Options flow
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"color_presets": "Evening Warm"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Evening Warm", "delete": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "Evening Warm" not in hass.states.get(preset_entity).attributes["options"]

    # When empty, presets_menu jumps directly to save_preset form
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "save_preset"
    flow = result["flow_id"]
    assert (await hass.config_entries.options.async_configure(flow, {"name": "  "}))["errors"] == {"name": "name_empty"}
    assert (await hass.config_entries.options.async_configure(flow, {"name": "x" * (PROFILE_NAME_MAX + 1)}))[
        "errors"
    ] == {"name": "name_too_long"}
    result = await hass.config_entries.options.async_configure(flow, {"name": "Balanced Community"})
    assert result["errors"] == {"name": "preset_name_taken"}
    # The refused name stays in the form
    assert (
        next(k for k in result["data_schema"].schema if k == "name").description["suggested_value"]
        == "Balanced Community"
    )
    result = await hass.config_entries.options.async_configure(flow, {"name": "Tank Night"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "Tank Night" in hass.states.get(preset_entity).attributes["options"]

    # preset_gone aborts
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    hass.config_entries.async_update_entry(aquasky, options={"keep_connected": True})
    res_gone = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets"})
    assert res_gone["type"] is FlowResultType.ABORT and res_gone["reason"] == "preset_gone"

    hass.config_entries.async_update_entry(
        aquasky, options={"keep_connected": True, "color_presets": [{"name": "Temp", "levels": [1, 2, 3, 4]}]}
    )
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"color_presets": "Temp"})
    hass.config_entries.async_update_entry(aquasky, options={"keep_connected": True})
    res_gone2 = await hass.config_entries.options.async_configure(result["flow_id"], {"name": "Temp2", "delete": False})
    assert res_gone2["type"] is FlowResultType.ABORT and res_gone2["reason"] == "preset_gone"

    # Max presets limit & reserved-name guard & incomplete lamp state
    full_presets = [{"name": f"Custom {n}", "levels": [n, 0, 0, 0]} for n in range(1, PRESETS_MAX + 1)]
    hass.config_entries.async_update_entry(aquasky, options={"keep_connected": True, "color_presets": full_presets})
    with pytest.raises(HomeAssistantError, match=f"At most {PRESETS_MAX}"):
        await hass.services.async_call(
            DOMAIN, "save_preset", {"entity_id": "light.aquasky_light", "name": "Overflow"}, blocking=True
        )
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "save_preset"})
    assert (await hass.config_entries.options.async_configure(result["flow_id"], {"name": "Overflow"}))["errors"] == {
        "base": "too_many_presets"
    }

    hass.config_entries.async_update_entry(
        aquasky, options={"keep_connected": True, "color_presets": [{"name": "Lamp P1", "levels": [1, 1, 1, 1]}]}
    )
    assert aquasky.runtime_data.all_presets()["Lamp P1"] == (100, 100, 100, 100)

    aquasky.runtime_data.state = LampState()
    with pytest.raises(HomeAssistantError, match="current state"):
        await aquasky.runtime_data.async_save_color_preset("NoState")
    result = await hass.config_entries.options.async_init(aquasky.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "presets_menu"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "save_preset"})
    assert (await hass.config_entries.options.async_configure(result["flow_id"], {"name": "NoState"}))["errors"] == {
        "base": "no_lamp_state"
    }


async def test_aquasky_unreadable_presets_logged_on_start(hass: HomeAssistant, facebd_lamp: FakeFacebdLamp):
    entry = aquasky_entry(color_presets=[{"name": "Good", "levels": [1, 2, 3, 4]}, {"name": "Bad", "levels": [999]}])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [p.name for p in entry.runtime_data.color_presets] == ["Good"]
    assert any("1 unreadable color presets" in line for line in entry.runtime_data.stats.log)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_aquasky_effect_select_auto_and_save_profile_service(
    hass: HomeAssistant, aquasky: MockConfigEntry, facebd_lamp: FakeFacebdLamp
):
    """Test top-level effect select, fluvalble.set_auto_program (FACEBD), and fluvalble.save_profile service."""
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_effect", "option": "thunderstorm"}, blocking=True
    )
    assert facebd_lamp.effect == 1 and hass.states.get("light.aquasky_light").attributes["effect"] == "thunderstorm"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_effect", "option": "off"}, blocking=True
    )
    assert facebd_lamp.effect == 0

    await hass.services.async_call(
        DOMAIN,
        "set_auto_program",
        {
            "entity_id": "light.aquasky_light",
            "sunrise": "07:30",
            "sunrise_ramp_min": 45,
            "sunset": "19:30",
            "sunset_ramp_min": 30,
            "sleep": "22:30",
            "day": {"red": 35, "green": 35, "blue": 20, "white": 80},
            "night": {"blue": 5},
            "activate": True,
        },
        blocking=True,
    )
    assert facebd_lamp.mode == 1 and facebd_lamp.sunrise == [450, 495] and facebd_lamp.sunset == [1140, 1170]
    assert facebd_lamp.sleep == 1350 and facebd_lamp.day == bytes((35, 35, 20, 80))

    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.aquasky_mode", "option": "manual"}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN,
        "set_auto_program",
        {
            "entity_id": "light.aquasky_light",
            "sunrise": "08:00",
            "sunset": "20:00",
            "day": {"white": 60},
            "activate": False,
        },
        blocking=True,
    )
    assert facebd_lamp.mode == 0 and facebd_lamp.sleep == 0xFFFF

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "set_auto_program",
            {"entity_id": "light.aquasky_light", "sunrise": "08:00", "sunset": "20:00", "day": {"pink": 50}},
            blocking=True,
        )
    with pytest.raises(HomeAssistantError) as bad_ramp:
        await aquasky.runtime_data.async_set_auto_program(
            AutoProgram(480, 999, 1200, 30, None, (0, 0, 0, 0), (0, 0, 0, 0)), activate=False
        )
    # Own translation key per reason, so the whole message follows the user's language.
    assert bad_ramp.value.translation_key == "auto_bad_ramp"
    assert bad_ramp.value.translation_placeholders == {"max": "240"}

    # fluvalble.save_profile with custom name + validation errors
    await hass.services.async_call(
        DOMAIN, "save_profile", {"entity_id": "light.aquasky_light", "name": "Planted"}, blocking=True
    )
    assert [p.name for p in aquasky.runtime_data.profiles] == ["Planted"]
    facebd_lamp.pro_count = 2
    facebd_lamp.pro_times = [480, 720] + [0] * 10
    facebd_lamp.pro_levels = bytes((0, 0, 0, 0, 10, 20, 30, 40)) + bytes(40)
    with pytest.raises(HomeAssistantError, match="already named Planted"):
        await hass.services.async_call(
            DOMAIN, "save_profile", {"entity_id": "light.aquasky_light", "name": "Planted"}, blocking=True
        )
    with pytest.raises(HomeAssistantError, match="enter a profile name"):
        await hass.services.async_call(
            DOMAIN, "save_profile", {"entity_id": "light.aquasky_light", "name": "   "}, blocking=True
        )
    with pytest.raises(HomeAssistantError, match=f"at most {PROFILE_NAME_MAX}"):
        await hass.services.async_call(
            DOMAIN,
            "save_profile",
            {"entity_id": "light.aquasky_light", "name": "x" * (PROFILE_NAME_MAX + 1)},
            blocking=True,
        )


async def test_reef_keeps_existing_entities_and_gates_aquasky_features(hass: HomeAssistant, setup, lamp):
    """Reef Nano 4.0 keeps all upstream entities untouched and gates presets, effect select, and set_auto_program."""
    # AquaSky-only entities are strictly gated off on Reef Nano 4.0
    assert hass.states.get("select.reefnano4_0_000001_preset") is None
    assert hass.states.get("select.reefnano4_0_000001_effect") is None
    with pytest.raises(HomeAssistantError, match="does not support colour presets"):
        await hass.services.async_call(
            DOMAIN, "save_preset", {"entity_id": "light.reefnano4_0_000001_light", "name": "Reef"}, blocking=True
        )

    # All existing upstream Reef entities remain present
    assert hass.states.get("button.reefnano4_0_000001_save_profile") is not None
    assert hass.states.get("select.reefnano4_0_000001_profile") is not None
    assert hass.states.get("select.reefnano4_0_000001_weather_effects") is not None
    assert hass.states.get("number.reefnano4_0_000001_weather_effect_minutes") is not None

    # fluvalble.set_auto_program rejects FFF0 lamps without touching the lamp
    commands_before = len(lamp.commands)
    with pytest.raises(HomeAssistantError, match=r"only supported on AquaSky 3\.0"):
        await hass.services.async_call(
            DOMAIN,
            "set_auto_program",
            {
                "entity_id": "light.reefnano4_0_000001_light",
                "sunrise": "08:00",
                "sunrise_ramp_min": 30,
                "sunset": "18:00",
                "sunset_ramp_min": 45,
                "sleep": "21:30",
                "day": {"pink": 20, "cyan": 60, "blue": 90, "purple": 50, "cold_white": 30},
                "night": {"blue": 5},
                "activate": True,
            },
            blocking=True,
        )
    assert len(lamp.commands) == commands_before
