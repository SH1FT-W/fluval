"""Die Integration als Ganzes gegen die nachgebaute Lampe."""

from __future__ import annotations

import ast
import asyncio
from datetime import timedelta
import json
from pathlib import Path
import re
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.fluvalble.binary_sensor import FluvalReachable
from custom_components.fluvalble.ble import FluvalError, NotInRange
from custom_components.fluvalble.const import DOMAIN, POLL_MAX
from custom_components.fluvalble.diagnostics import async_get_config_entry_diagnostics
from custom_components.fluvalble.protocol import EffectWindow

from .conftest import ENTRY_ID, MAC, UID, FakeLamp, old_entry

ROOT = Path(__file__).parent.parent
TRANSLATIONS = ROOT / "custom_components/fluvalble/translations"

P = "aquarium_fluval_reef_nano_4_0_led"
LIGHT = f"light.{P}_light"
MODE = f"select.{P}_mode"
REACH = f"binary_sensor.{P}_reachable"
NUM = {c: f"number.{P}_{c}" for c in ("pink", "cyan", "blue", "purple", "cold_white")}

# So stehen die 14 Entitäten in einer bestehenden Installation (Entity-ID, unique_id).
OLD = [
    (REACH, f"{UID}_connection"),
    (f"button.{P}_identify", f"{UID}_identify"),
    (f"button.{P}_sync_clock", f"{UID}_sync_clock"),
    (MODE, f"{UID}_mode"),
    (f"sensor.{P}_signal_strength", f"{UID}_rssi"),
    (f"sensor.{P}_last_seen", f"{UID}_last_seen"),
    (f"sensor.{P}_source", f"{UID}_active_connection_source"),
    (f"sensor.{P}_connection_mode", f"{UID}_connection_mode"),
    (LIGHT, f"{UID}_light"),
    (NUM["pink"], f"{UID}_channel_1"),
    (NUM["cyan"], f"{UID}_channel_2"),
    (NUM["blue"], f"{UID}_channel_3"),
    (NUM["purple"], f"{UID}_channel_4"),
    (NUM["cold_white"], f"{UID}_channel_5"),
]


@pytest.fixture
def registered(hass: HomeAssistant):
    """Registry wie in einer bestehenden Installation (Entity-IDs mit Raum-Präfix „aquarium_“)."""
    entry = old_entry()
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    for entity_id, uid in OLD:
        domain, object_id = entity_id.split(".")
        reg.async_get_or_create(domain, DOMAIN, uid, suggested_object_id=object_id, config_entry=entry)
    return entry


@pytest.fixture
async def prod(hass: HomeAssistant, registered, lamp: FakeLamp):
    assert await hass.config_entries.async_setup(registered.entry_id)
    await hass.async_block_till_done()
    yield registered
    if registered.state.recoverable and hass.config_entries.async_get_entry(registered.entry_id):
        await hass.config_entries.async_unload(registered.entry_id)
        await hass.async_block_till_done()


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float = 30) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def call(hass: HomeAssistant, domain: str, service: str, entity_id: str, **data) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


async def set_value(hass: HomeAssistant, channel: str, value: int) -> None:
    await call(hass, "number", "set_value", NUM[channel], value=value)


# --- Umstieg ----------------------------------------------------------------------------------------------------


async def test_old_entry_keeps_ids_and_options(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Gleiche unique_ids wie die alte Integration → Automationen, Skripte, Dashboards laufen weiter."""
    reg = er.async_get(hass)
    for entity_id, uid in OLD:
        assert reg.async_get_entity_id(entity_id.split(".")[0], DOMAIN, uid) == entity_id
    assert prod.minor_version == 2
    assert prod.options == {"keep_connected": True}
    assert hass.states.get(LIGHT).state == STATE_ON
    assert hass.states.get(MODE).state == "manual"
    assert hass.states.get(NUM["pink"]).state == "22"
    assert hass.states.get(LIGHT).attributes["rgb_color"] == (114, 74, 255)  # wie die alte Integration
    assert hass.states.get(REACH).attributes["gatt_connected"] is True
    # neue Entitäten bekommen dasselbe Präfix
    assert hass.states.get(f"switch.{P}_hold_state").state == STATE_ON
    assert hass.states.get(f"button.{P}_reconnect")
    assert hass.states.get(f"sensor.{P}_timed_effects").state == "1"
    # weggefallen: Verbindungsmodus (war nur ein Spiegel der Option)
    assert hass.states.get(f"sensor.{P}_connection_mode") is None
    # Firmware ins Gerät
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, MAC), ENTRY_ID)
    assert device is not None and device.sw_version == "14"
    # Uhr nach dem Verbinden gestellt
    assert len(lamp.clock) >= 1


async def test_on_demand_option_migrated(hass: HomeAssistant, lamp: FakeLamp):
    entry = old_entry(active_time=120, lamp_profile="auto", ping_interval=10, restore_previous_mode=False)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.options == {"keep_connected": False}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_version1_and_future_versions(hass: HomeAssistant, lamp: FakeLamp):
    entry = old_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, version=1, minor_version=1)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (entry.version, entry.minor_version) == (2, 2)
    await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(entry, version=3)
    assert not await hass.config_entries.async_setup(entry.entry_id)


# --- Verfügbarkeit ----------------------------------------------------------------------------------------------


async def test_unavailable_until_lamp_answers(
    hass: HomeAssistant, registered, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Alter Fehler: nach dem Neuladen zeigte HA 0 %/aus, obwohl die Lampe nicht verbunden war."""
    lamp.in_range = False
    assert await hass.config_entries.async_setup(registered.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE
    assert hass.states.get(NUM["blue"]).state == STATE_UNAVAILABLE
    assert hass.states.get(REACH).state == STATE_OFF
    with pytest.raises(HomeAssistantError, match="not reachable by any"):
        await hass.data["entity_components"]["number"].get_entity(NUM["blue"]).async_set_native_value(10)
    lamp.in_range = True
    await tick(hass, freezer)
    assert hass.states.get(LIGHT).state == STATE_ON
    assert hass.states.get(NUM["blue"]).state == "100"


async def test_stale_then_unavailable_and_repair_issue(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    issues = ir.async_get(hass)
    await lamp.client.disconnect()
    lamp.offline = True
    await tick(hass, freezer, 5)
    assert hass.states.get(LIGHT).state == STATE_ON  # kurze Funkstille: letzte Werte gelten noch
    await tick(hass, freezer, 200)
    assert hass.states.get(LIGHT).state == STATE_UNAVAILABLE
    assert hass.states.get(REACH).state == STATE_OFF
    assert "BleakOutOfConnectionSlots" in hass.states.get(REACH).attributes["last_error"]
    assert issues.async_get_issue(DOMAIN, f"unreachable_{ENTRY_ID}") is None
    for _ in range(12):
        await tick(hass, freezer, 300)  # seltener versuchen (bis alle 5 Minuten)
    assert issues.async_get_issue(DOMAIN, f"unreachable_{ENTRY_ID}") is not None
    lamp.offline = False
    await tick(hass, freezer, 300)
    assert hass.states.get(LIGHT).state == STATE_ON
    assert issues.async_get_issue(DOMAIN, f"unreachable_{ENTRY_ID}") is None
    assert prod.runtime_data.update_interval == timedelta(seconds=30)


async def test_remove_entry_leaves_nothing_behind(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory, hass_storage
):
    """A lamp that is gone for good is the usual reason to remove it: neither its file nor its repair may stay."""
    await lamp.client.disconnect()
    lamp.offline = True
    for _ in range(14):
        await tick(hass, freezer, 300)
    issue = (DOMAIN, f"unreachable_{ENTRY_ID}")
    assert issue in ir.async_get(hass).issues
    await hass.config_entries.async_unload(ENTRY_ID)
    await hass.async_block_till_done()
    assert f"{DOMAIN}.{ENTRY_ID}" in hass_storage
    await hass.config_entries.async_remove(ENTRY_ID)
    await tick(hass, freezer, 60)  # no delayed save brings the file back
    assert f"{DOMAIN}.{ENTRY_ID}" not in hass_storage
    assert issue not in ir.async_get(hass).issues


async def test_long_outage_backoff_does_not_overflow(hass: HomeAssistant, prod):
    """A lamp unreachable for hours: the backoff stays at POLL_MAX instead of overflowing timedelta."""
    c = prod.runtime_data
    c.stats.failures_in_row = 60
    c._failure(NotInRange("out of range"))
    assert c.update_interval == POLL_MAX


async def test_reconnects_after_drop(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    c = prod.runtime_data
    await lamp.client.disconnect()
    assert not c.link.connected and c.link.stats["disconnects"] == 1
    await tick(hass, freezer, 4)
    assert lamp.connects == 2
    assert hass.states.get(REACH).attributes["gatt_connected"] is True


async def test_advertisement_triggers_connect(hass: HomeAssistant, prod, lamp: FakeLamp):
    c = prod.runtime_data
    await c.link.disconnect()
    lamp.offline = True
    await hass.async_block_till_done()
    lamp.offline = False
    info = type("Info", (), {"rssi": -64, "source": "02:00:00:00:00:A1"})()
    c._on_advertisement(info, None)
    await hass.async_block_till_done()
    assert c.rssi == -64
    assert c.link.connected


async def test_advertisement_rssi_throttled(hass: HomeAssistant, prod):
    """Werbepakete schreiben die Entitäten nur bei sichtbarer RSSI-Änderung oder anderem Proxy."""
    c = prod.runtime_data
    calls: list[None] = []
    remove = c.async_add_listener(lambda: calls.append(None))
    c.rssi, c.advert_source = None, None

    def advert(rssi: int, source: str = "AA:BB:CC:00:00:01") -> None:
        c._on_advertisement(type("Info", (), {"rssi": rssi, "source": source})(), None)

    advert(-60)
    advert(-62)  # kleine Schwankung: nichts schreiben
    advert(-70)  # deutlich schwächer
    advert(-70, "AA:BB:CC:00:00:02")  # anderer Proxy
    assert len(calls) == 3 and c.rssi == -70
    remove()


async def test_notify_error_does_not_break_link(hass: HomeAssistant, prod):
    """Ein Fehler beim Verarbeiten einer Rückmeldung wird geloggt, der bleak-Rückruf läuft weiter."""
    link = prod.runtime_data.link
    original = link._on_status
    link._on_status = lambda frame: (_ for _ in ()).throw(ValueError("kaputt"))
    link._on_notify(None, bytearray(b"\xd2\xa1\x01\x01"))  # darf nicht abstürzen
    link._on_status = original


async def test_write_error_reconnects(hass: HomeAssistant, prod, lamp: FakeLamp):
    lamp.drop_on_write = True
    with pytest.raises(HomeAssistantError, match="Could not connect"):
        await set_value(hass, "blue", 50)
    await set_value(hass, "blue", 50)  # nächster Befehl verbindet neu
    assert lamp.channels[2] == 50


async def test_hanging_proxy_times_out(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Ein Befehl darf nie minutenlang hängen (passiert mit der alten Integration)."""
    lamp.hang = True
    with (
        patch("custom_components.fluvalble.ble.OPERATION_TIMEOUT", 0.05),
        pytest.raises(HomeAssistantError, match="did not answer"),
    ):
        await set_value(hass, "blue", 50)
    lamp.hang = False
    assert not prod.runtime_data.link.connected
    await set_value(hass, "blue", 50)
    assert lamp.channels[2] == 50


async def test_slow_connect_is_not_cancelled(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Ein langsamer Verbindungsaufbau läuft zu Ende – abbrechen hinterließe eine verwaiste Proxy-Verbindung."""
    link = prod.runtime_data.link
    await link.disconnect()
    lamp.connect_delay = 0.2
    with patch("custom_components.fluvalble.ble.OPERATION_TIMEOUT", 0.1):
        await set_value(hass, "blue", 50)
    assert lamp.channels[2] == 50 and link.connected


async def test_stop_during_connect_leaves_no_connection(hass: HomeAssistant, prod, lamp: FakeLamp):
    """stop() while a connect is still running: the connection made afterwards is closed, not kept."""
    link = prod.runtime_data.link
    await link.disconnect()
    lamp.connect_delay = 0.2
    task = hass.async_create_task(link.status())
    await asyncio.sleep(0.05)  # connecting via the proxy
    await link.stop()
    with pytest.raises(FluvalError):
        await task
    assert lamp.connects == 2  # the connect did finish ...
    assert lamp.client is None and not link.connected  # ... and was closed again


async def test_unload_waits_for_refresh_started_by_advertisement(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Work started from callbacks belongs to the entry: unloading waits for it, nothing connects afterwards."""
    c = prod.runtime_data
    await c.link.disconnect()
    await hass.async_block_till_done()
    lamp.connect_delay = 0.2
    c._on_advertisement(type("Info", (), {"rssi": -64, "source": "02:00:00:00:00:A1"})(), None)
    await asyncio.sleep(0.05)  # connecting via the proxy
    await hass.config_entries.async_unload(prod.entry_id)
    connects = lamp.connects
    await asyncio.sleep(0.3)
    await hass.async_block_till_done()
    assert lamp.connects == connects  # nothing left running after the unload
    assert lamp.client is None


async def test_queue_wait_is_limited(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Wer hinter einem hängenden Vorgang wartet, bekommt nach QUEUE_TIMEOUT eine Absage."""
    link = prod.runtime_data.link
    await link._lock.acquire()
    try:
        with (
            patch("custom_components.fluvalble.ble.QUEUE_TIMEOUT", 0.05),
            pytest.raises(HomeAssistantError, match="did not answer"),
        ):
            await set_value(hass, "blue", 50)
    finally:
        link._lock.release()


async def test_lamp_without_fluval_service(hass: HomeAssistant, registered, lamp: FakeLamp):
    lamp.without_fff0 = True
    assert await hass.config_entries.async_setup(registered.entry_id)
    await hass.async_block_till_done()
    c = registered.runtime_data
    assert "FFF0" in (c.stats.last_error or "")
    assert not c.link.connected


async def test_no_answer_to_status(hass: HomeAssistant, prod, lamp: FakeLamp):
    lamp.silent = True
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await set_value(hass, "blue", 50)
    lamp.silent = False


# --- Kanäle wie im Tageslicht-Skript ----------------------------------------------------------------------------


async def test_number_sets_one_channel(hass: HomeAssistant, prod, lamp: FakeLamp):
    lamp.writes.clear()
    await set_value(hass, "blue", 83)
    assert lamp.channels == [22, 77, 83, 66, 44]
    assert lamp.commands[-1] == {3: 22, 4: 77, 5: 83, 6: 66, 7: 44, 14: 0}
    assert hass.states.get(NUM["blue"]).state == "83"


async def test_night_phase_all_zero_turns_off(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Alt: Kanäle 0 ließen die Lampe violett glimmen, erst light.turn_off machte sie aus."""
    for channel in NUM:
        await set_value(hass, channel, 0)
    assert lamp.power is False
    assert lamp.channels == [0, 0, 0, 0, 0]
    assert hass.states.get(LIGHT).state == STATE_OFF
    await call(hass, "light", "turn_off", LIGHT)  # Skript schaltet zusätzlich aus – schadet nicht
    assert lamp.power is False


async def test_morning_channel_turns_lamp_on(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Alt: number.set_value schaltete die Lampe nicht ein."""
    for channel in NUM:
        await set_value(hass, channel, 0)  # Nachtphase: aus
    await set_value(hass, "blue", 17)
    assert lamp.power is True
    assert lamp.commands[-2:] == [{2: True}, {3: 0, 4: 0, 5: 17, 6: 0, 7: 0, 14: 0}]
    assert hass.states.get(LIGHT).state == STATE_ON


async def test_channel_switches_to_manual(hass: HomeAssistant, prod, lamp: FakeLamp):
    lamp.mode = 1
    await prod.runtime_data.async_refresh()
    await set_value(hass, "cyan", 10)
    assert lamp.mode == 0
    assert lamp.commands[-2] == {1: 0}


async def test_set_channels_service_with_transition(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    await hass.services.async_call(
        DOMAIN,
        "set_channels",
        {"entity_id": LIGHT, "pink": 0, "cyan": 0, "blue": 25, "purple": 10, "cold_white": 0},
        blocking=True,
    )
    assert lamp.channels == [0, 0, 25, 10, 0]
    await hass.services.async_call(
        DOMAIN, "set_channels", {"entity_id": LIGHT, "blue": 45, "transition": 8}, blocking=True
    )
    assert lamp.channels[2] == 30  # erster von 4 Schritten sofort
    for _ in range(4):
        await tick(hass, freezer, 2)
    assert lamp.channels == [0, 0, 45, 10, 0]


async def test_fade_out_keeps_last_mix(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    """Off with a transition, then on: the mix from before, not the last barely lit step."""
    await call(hass, "light", "turn_off", LIGHT, transition=20)
    for _ in range(12):
        await tick(hass, freezer, 2)
    assert not any(lamp.channels) and lamp.power is False
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.channels == [22, 77, 100, 66, 44]


async def test_set_channels_needs_a_channel(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Only a transition: refused, the running program stays."""
    await call(hass, "select", "select_option", MODE, option="professional")
    with pytest.raises(ServiceValidationError, match="at least one channel"):
        await hass.services.async_call(DOMAIN, "set_channels", {"entity_id": LIGHT, "transition": 5}, blocking=True)
    assert hass.states.get(MODE).state == "professional"


async def test_scene_sets_all_channels(hass: HomeAssistant, prod, lamp: FakeLamp):
    """A scene sets all sliders at the same moment: every channel arrives, in one command."""
    assert await async_setup_component(hass, "homeassistant", {}) and await async_setup_component(hass, "scene", {})
    lamp.write_delay = 0.01
    goal = {"pink": 5, "cyan": 15, "blue": 25, "purple": 35, "cold_white": 45}
    before = len(lamp.commands)
    states = {NUM[channel]: {"state": str(value)} for channel, value in goal.items()}
    await hass.services.async_call("scene", "apply", {"entities": states}, blocking=True)
    assert lamp.channels == [5, 15, 25, 35, 45]
    assert len(lamp.commands) == before + 1


async def test_same_value_for_all_channels(hass: HomeAssistant, prod, lamp: FakeLamp):
    """number.set_value with several sliders as target."""
    lamp.write_delay = 0.01
    await call(hass, "number", "set_value", list(NUM.values()), value=30)
    assert lamp.channels == [30] * 5
    await call(hass, "number", "set_value", list(NUM.values()), value=0)
    assert lamp.power is False


async def test_sliders_during_a_command(hass: HomeAssistant, prod, lamp: FakeLamp):
    """A second slider moved while the first command is still on its way does not take the first one back."""
    c = prod.runtime_data
    lamp.write_delay = 0.05
    first = asyncio.create_task(c.async_set_channel("pink", 60))
    await asyncio.sleep(0.01)
    await asyncio.gather(first, c.async_set_channel("cyan", 10))
    assert lamp.channels == [60, 10, 100, 66, 44]


async def test_scene_channels_report_a_failure(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Every slider of a failed common command reports the error, and the next command works."""
    c = prod.runtime_data
    lamp.ignore = 2
    results = await asyncio.gather(
        *(c.async_set_channel(channel, 50) for channel in ("pink", "cyan", "blue")), return_exceptions=True
    )
    assert [type(r) for r in results] == [HomeAssistantError] * 3
    await set_value(hass, "pink", 50)
    assert lamp.channels[0] == 50


async def test_cancelled_slider_does_not_lose_the_others(hass: HomeAssistant, prod, lamp: FakeLamp):
    """A script stopped while its slider command is sent: the sliders that waited with it are sent."""
    c = prod.runtime_data
    send = c.link.send
    hang = True

    async def slow(frame):
        if hang:
            await asyncio.Event().wait()
        await send(frame)

    with patch.object(c.link, "send", side_effect=slow):
        first = asyncio.create_task(c.async_set_channel("pink", 60))
        second = asyncio.create_task(c.async_set_channel("cyan", 10))
        await asyncio.sleep(0.01)
        hang = False
        first.cancel()
        async with asyncio.timeout(1):
            await second
    assert lamp.channels[:2] == [60, 10]

    # Cancelled before anything was sent: the value does not turn up in a later command.
    alone = asyncio.create_task(c.async_set_channel("blue", 1))
    await asyncio.sleep(0)
    alone.cancel()
    await asyncio.gather(alone, return_exceptions=True)
    await c.async_set_channel("pink", 61)
    assert lamp.channels[:3] == [61, 10, 100]


async def test_new_command_cancels_fade(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    await call(hass, "light", "turn_off", LIGHT, transition=20)
    await set_value(hass, "blue", 60)
    await tick(hass, freezer, 30)
    assert lamp.channels[2] == 60
    assert lamp.power is True


async def test_fade_step_failure_is_tolerated(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    await hass.services.async_call(
        DOMAIN, "set_channels", {"entity_id": LIGHT, "blue": 40, "transition": 6}, blocking=True
    )
    assert lamp.channels[2] == 80
    lamp.ignore = 99  # alle weiteren Schritte werden verschluckt → nur Protokoll, kein Absturz
    for _ in range(4):
        await tick(hass, freezer, 2)
    assert lamp.channels[2] == 80
    lamp.ignore = 2
    with pytest.raises(HomeAssistantError, match="did not take"):
        await hass.services.async_call(
            DOMAIN, "set_channels", {"entity_id": LIGHT, "blue": 0, "transition": 6}, blocking=True
        )
    lamp.ignore = 0


# --- Licht ------------------------------------------------------------------------------------------------------


async def test_turn_on_without_color_never_white(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Alt: turn_on ohne Farbe bei Kanälen 0 → 100 % Weiß-Blitz."""
    zero = dict.fromkeys(NUM, 0)
    await hass.services.async_call(DOMAIN, "set_channels", {"entity_id": LIGHT, **zero}, blocking=True)
    assert lamp.power is False
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.channels == [22, 77, 100, 66, 44]  # letzte Mischung
    assert lamp.power is True


async def test_turn_on_default_is_dim_blue(hass: HomeAssistant, registered, lamp: FakeLamp):
    lamp.power, lamp.channels = False, [0, 0, 0, 0, 0]
    assert await hass.config_entries.async_setup(registered.entry_id)
    await hass.async_block_till_done()
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.channels == [0, 0, 20, 0, 0]
    await call(hass, "light", "turn_on", LIGHT)  # schon an: nichts
    await hass.config_entries.async_unload(registered.entry_id)


async def test_turn_off_keeps_channels(hass: HomeAssistant, prod, lamp: FakeLamp):
    await call(hass, "light", "turn_off", LIGHT)
    assert lamp.power is False and lamp.channels == [22, 77, 100, 66, 44]
    assert hass.states.get(LIGHT).state == STATE_OFF
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.power is True and lamp.channels == [22, 77, 100, 66, 44]


async def test_turn_on_with_transition(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    await call(hass, "light", "turn_off", LIGHT)
    await call(hass, "light", "turn_on", LIGHT, transition=4)
    for _ in range(3):
        await tick(hass, freezer, 2)
    assert lamp.channels == [22, 77, 100, 66, 44]


async def test_script_restart_branch(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Wiederanlauf im Skript: rgb_color [0,0,255] + Helligkeit – blau/violett, kein Weiß."""
    await call(hass, "light", "turn_off", LIGHT)
    await call(hass, "light", "turn_on", LIGHT, rgb_color=[0, 0, 255], brightness=43)
    print("RGB", lamp.channels)
    assert max(lamp.channels) == 17
    assert lamp.channels[4] <= 1  # (fast) kein Weiß
    assert lamp.power is True


async def test_rgb_keeps_brightness_and_brightness_keeps_mix(hass: HomeAssistant, prod, lamp: FakeLamp):
    await call(hass, "light", "turn_on", LIGHT, brightness=128)
    assert lamp.channels == [11, 39, 50, 33, 22]
    await call(hass, "light", "turn_on", LIGHT, rgb_color=[255, 255, 255])
    assert max(lamp.channels) == 50 and lamp.channels[4] == 50


async def test_effects(hass: HomeAssistant, prod, lamp: FakeLamp):
    await call(hass, "light", "turn_off", LIGHT)
    await call(hass, "light", "turn_on", LIGHT, effect="lightning")
    assert lamp.effect == 1 and lamp.power
    state = hass.states.get(LIGHT)
    assert state.attributes["effect"] == "lightning" and state.attributes["color_mode"] == "onoff"
    await call(hass, "light", "turn_on", LIGHT, effect="off")
    assert lamp.effect == 0 and lamp.channels == [22, 77, 100, 66, 44]
    assert hass.states.get(LIGHT).attributes["effect"] == "off"


async def test_unknown_effect_is_rejected(hass: HomeAssistant, prod, lamp: FakeLamp):
    """An effect name this model does not have (typo, AquaSky-only effect) must not silently end a running effect."""
    await call(hass, "light", "turn_on", LIGHT, effect="lightning")
    with pytest.raises(ServiceValidationError, match="does not support effect thunderstorm"):
        await call(hass, "light", "turn_on", LIGHT, effect="thunderstorm")
    assert lamp.effect == 1 and hass.states.get(LIGHT).attributes["effect"] == "lightning"
    await call(hass, "light", "turn_on", LIGHT, effect="Crescent moon")  # name of the old integration still works
    assert lamp.effect == 4


async def test_mode_select(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    await call(hass, "select", "select_option", MODE, option="automatic")
    assert lamp.mode == 1
    lamp.channels = [5, 5, 5, 5, 5]  # Programm der Lampe läuft
    await tick(hass, freezer, 120)
    assert lamp.channels == [5, 5, 5, 5, 5]  # HA hält in Automatik keine Kanäle
    await call(hass, "light", "turn_off", LIGHT)
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.mode == 1 and lamp.power is True  # in Automatik nur einschalten
    await call(hass, "select", "select_option", MODE, option="manual")
    assert lamp.mode == 0


async def test_command_not_taken_is_repeated(hass: HomeAssistant, prod, lamp: FakeLamp):
    lamp.ignore = 1
    await set_value(hass, "blue", 40)
    assert lamp.channels[2] == 40
    lamp.ignore = 2
    with pytest.raises(HomeAssistantError, match="did not take"):
        await set_value(hass, "blue", 30)
    assert hass.states.get(NUM["blue"]).state == "40"  # zeigt, was die Lampe wirklich hat


# --- Zustand halten ---------------------------------------------------------------------------------------------


async def test_late_echo_is_corrected(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    """Vorfall: nachts Kanäle 0, dann kam Violett 10 als späte Rückmeldung zurück."""
    await hass.services.async_call(
        DOMAIN,
        "set_channels",
        {"entity_id": LIGHT, "pink": 0, "cyan": 0, "blue": 25, "purple": 0, "cold_white": 0},
        blocking=True,
    )
    await tick(hass, freezer, 10)
    lamp.push({6: 10})
    await hass.async_block_till_done()
    assert lamp.channels == [0, 0, 25, 0, 0]
    assert prod.runtime_data.stats.restores == 1
    # höchstens einmal pro Minute
    lamp.push({6: 10})
    await hass.async_block_till_done()
    assert lamp.channels[3] == 10
    await tick(hass, freezer, 61)
    assert lamp.channels[3] == 0


async def test_lamp_turned_itself_on_is_switched_off(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Vorfall: Lampe ging morgens von selbst an."""
    await call(hass, "light", "turn_off", LIGHT)
    await tick(hass, freezer, 10)
    lamp.push({2: True})
    await hass.async_block_till_done()
    assert lamp.power is False


async def test_own_scene_after_power_on_is_overwritten(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    lamp.scene_on_power = [0, 0, 0, 0, 100]
    await call(hass, "light", "turn_off", LIGHT)
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.channels == [22, 77, 100, 66, 44]


async def test_mode_changed_outside_is_restored(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    lamp.mode = 2  # z. B. über die Fluval-App
    await tick(hass, freezer, 30)
    assert lamp.mode == 0


async def test_hold_off(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    await call(hass, "switch", "turn_off", f"switch.{P}_hold_state")
    assert hass.states.get(f"switch.{P}_hold_state").state == STATE_OFF
    lamp.push({6: 10})
    await tick(hass, freezer, 120)
    assert lamp.channels[3] == 10
    await call(hass, "switch", "turn_on", f"switch.{P}_hold_state")
    await tick(hass, freezer, 30)
    assert lamp.channels[3] == 66


async def test_restore_failure_is_tolerated(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    lamp.mode = 2
    lamp.ignore = 5
    await tick(hass, freezer, 30)
    assert prod.runtime_data.stats.restores == 1
    lamp.ignore = 0


async def test_desired_survives_restart(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    await call(hass, "light", "turn_off", LIGHT)
    await hass.config_entries.async_unload(prod.entry_id)
    await tick(hass, freezer, 5)  # gespeichert
    lamp.power = True  # Stromausfall: Lampe startet an
    assert await hass.config_entries.async_setup(prod.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 30)
    assert lamp.power is False


# --- Knöpfe, Dienste, Diagnose ----------------------------------------------------------------------------------


async def test_buttons(hass: HomeAssistant, prod, lamp: FakeLamp):
    await call(hass, "button", "press", f"button.{P}_identify")
    assert lamp.commands[-1] == {52: "find"}
    clocks = len(lamp.clock)
    await call(hass, "button", "press", f"button.{P}_sync_clock")
    assert len(lamp.clock) == clocks + 1
    assert lamp.clock[-1][0] == 0xCD
    await call(hass, "button", "press", f"button.{P}_reconnect")
    assert lamp.connects == 2
    lamp.offline = True
    with pytest.raises(HomeAssistantError, match="Could not connect"):
        await call(hass, "button", "press", f"button.{P}_reconnect")
    with pytest.raises(HomeAssistantError, match="Could not connect"):
        await call(hass, "button", "press", f"button.{P}_identify")


async def test_get_programs(hass: HomeAssistant, prod, lamp: FakeLamp):
    result = await hass.services.async_call(
        DOMAIN, "get_programs", {"entity_id": LIGHT}, blocking=True, return_response=True
    )
    programs = result[LIGHT]
    assert programs["auto"]["sunrise"] == "07:00" and programs["auto"]["sleep"] == "22:00"
    assert programs["professional"][1] == {
        "time": "10:00",
        "pink": 22,
        "cyan": 77,
        "blue": 100,
        "purple": 66,
        "cold_white": 44,
    }
    assert programs["timed_effects"][0]["weekdays"] == [0, 1, 2, 3, 4]


async def test_diagnostics(hass: HomeAssistant, prod, lamp: FakeLamp):
    diag = await async_get_config_entry_diagnostics(hass, prod)
    assert diag["entry"]["data"]["mac"] == "**REDACTED**"
    assert diag["state"]["channels"] == [22, 77, 100, 66, 44]
    assert diag["connection"]["source"] == "esp32-bluetooth-proxy-0000a1"
    assert diag["desired"]["channels"] == [22, 77, 100, 66, 44]
    assert "took over" in diag["stats"]["log"][0]


async def test_diagnostics_without_addresses(hass: HomeAssistant, prod, lamp: FakeLamp):
    """Users attach the file to a public issue: no address of the lamp or a proxy, also not inside error texts."""
    c = prod.runtime_data
    c.link.source_id = "02:00:00:00:00:A1"
    c.link.preferred = "02:00:00:00:00:a1"
    c.link.last_error = "BleakError: 02:00:00:00:00:02 not found"
    c.stats.log.append("dev_02_00_00_00_00_02 gone")
    diag = await async_get_config_entry_diagnostics(hass, prod)
    text = json.dumps(diag)
    assert not re.search(r"(?:[0-9A-F]{2}[:_-]){5}[0-9A-F]{2}", text, re.IGNORECASE)
    # Still comparable: the same address gets the same placeholder
    assert diag["connection"]["source_id"] == diag["connection"]["preferred_proxy"] == "address 1"
    assert diag["connection"]["last_error"] == "BleakError: address 2 not found"
    assert diag["stats"]["log"][-1] == "dev_address 2 gone"


async def test_on_demand_disconnects_when_idle(hass: HomeAssistant, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    entry = old_entry(active_time=120)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data
    assert c.link.connected
    await tick(hass, freezer, 31)
    assert not c.link.connected
    assert hass.states.get(LIGHT.replace(P, "reefnano4_0_000001")).state == STATE_ON  # Werte gelten weiter
    await tick(hass, freezer, 300)
    assert lamp.connects == 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_timed_effects_service(hass: HomeAssistant, prod, lamp):
    await hass.services.async_call(
        DOMAIN,
        "set_timed_effects",
        {
            "entity_id": LIGHT,
            "windows": [
                {"start": "21:30", "end": "22:00", "effect": "crescent_moon"},
                {"start": "12:00", "end": "12:10", "effect": "lightning", "weekdays": ["sat", "sun"], "enabled": False},
            ],
        },
        blocking=True,
    )
    blob = lamp.effect_schedule
    assert len(blob) == 42
    assert list(blob[:6]) == [0x80 | 0x7F, 21, 30, 22, 0, 4]  # jeden Tag, Mondsichel
    assert list(blob[6:12]) == [0b1000001, 12, 0, 12, 10, 1]  # Sa (Bit 6) + So (Bit 0), aus
    assert blob[12:] == bytes(30)
    sensor = next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_timed_effects"))
    assert sensor.attributes["windows"][0]["effect"] == "crescent_moon"
    await hass.services.async_call(DOMAIN, "set_timed_effects", {"entity_id": LIGHT, "windows": []}, blocking=True)
    assert lamp.effect_schedule == bytes(42)


async def test_weather_effects(hass: HomeAssistant, prod, lamp, freezer):
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async def tick(seconds: float) -> None:
        freezer.tick(seconds)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    hass.states.async_set("weather.wetterstation", "cloudy", {})
    result = await hass.config_entries.options.async_init(prod.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"keep_connected": True, "weather_entity": "weather.wetterstation"}
    )
    await hass.async_block_till_done()
    select = f"select.{P}_weather_effects"
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "storm"}, blocking=True)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": f"number.{P}_weather_effect_minutes", "value": 5}, blocking=True
    )
    await hass.async_block_till_done()
    assert lamp.effect == 0  # nur Wolken, Modus „nur Gewitter“
    hass.states.async_set("weather.wetterstation", "lightning-rainy", {})
    await hass.async_block_till_done()
    assert lamp.effect == 1
    await tick(5 * 60 + 1)
    assert lamp.effect == 0 and lamp.channels == [22, 77, 100, 66, 44]  # zurück zur Mischung
    # höchstens einmal pro Stunde
    hass.states.async_set("weather.wetterstation", "cloudy", {})
    hass.states.async_set("weather.wetterstation", "lightning", {})
    await hass.async_block_till_done()
    assert lamp.effect == 0
    await tick(3600)
    hass.states.async_set("weather.wetterstation", "partlycloudy", {})
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select, "option": "storm_clouds"}, blocking=True
    )
    await hass.async_block_till_done()
    assert lamp.effect == 3  # Wolken-Effekt
    # Licht aus → kein Wetter-Effekt
    await tick(3600 + 5 * 60)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    hass.states.async_set("weather.wetterstation", "lightning", {})
    await hass.async_block_till_done()
    assert lamp.effect == 0


async def test_weather_effect_start_failure_resets(hass: HomeAssistant, prod, lamp):
    """Scheitert der Effekt-Befehl, wird der Wetter-Effekt verworfen (sonst bliebe er als „läuft“ hängen)."""
    from custom_components.fluvalble.coordinator import FluvalCoordinator

    hass.states.async_set("weather.wetterstation", "cloudy", {})
    result = await hass.config_entries.options.async_init(prod.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"keep_connected": True, "weather_entity": "weather.wetterstation"}
    )
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": f"select.{P}_weather_effects", "option": "storm"}, blocking=True
    )
    coordinator = prod.runtime_data
    with (
        patch.object(FluvalCoordinator, "async_set_effect", side_effect=HomeAssistantError("Lampe weg")),
        patch("custom_components.fluvalble.coordinator._LOGGER.warning") as warning,
    ):
        hass.states.async_set("weather.wetterstation", "lightning", {})
        await hass.async_block_till_done()
    assert coordinator._fx_effect == 0 and coordinator._fx_cancel is None
    assert warning.call_count == 1 and "weather effect not started" in warning.call_args.args[0]
    assert lamp.effect == 0


async def test_set_pro_program(hass: HomeAssistant, prod, lamp):
    day = {"pink": 22, "cyan": 77, "blue": 100, "purple": 66, "cold_white": 44}
    await hass.services.async_call(
        DOMAIN,
        "set_pro_program",
        {
            "entity_id": LIGHT,
            "points": [
                {"time": "22:00"},
                {"time": "09:00"},
                {"time": "10:00", **day},
                {"time": "19:40", **day},
                {"time": "20:00", "blue": 25, "purple": 10},
            ],
        },
        blocking=True,
    )
    assert lamp.pro == bytes(
        (
            5,
            9,
            0,
            0,
            0,
            0,
            0,
            0,
            10,
            0,
            22,
            77,
            100,
            66,
            44,
            19,
            40,
            22,
            77,
            100,
            66,
            44,
            20,
            0,
            0,
            0,
            25,
            10,
            0,
            22,
            0,
            0,
            0,
            0,
            0,
            0,
        )
    )
    assert lamp.mode == 2  # professional
    res = await hass.services.async_call(
        DOMAIN, "get_programs", {"entity_id": LIGHT}, blocking=True, return_response=True
    )
    assert res[LIGHT]["professional"][1] == {"time": "10:00", **day}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_pro_program",
            {"entity_id": LIGHT, "points": [{"time": "9:00"}, {"time": "9:00"}]},
            blocking=True,
        )


async def test_pro_program_error_is_english(hass: HomeAssistant, prod, lamp):
    """The detail of a rejected program reaches the user, so it must not be German in an English UI."""
    with pytest.raises(HomeAssistantError, match=r"Invalid professional program: every time may appear only once"):
        await hass.services.async_call(
            DOMAIN,
            "set_pro_program",
            {"entity_id": LIGHT, "points": [{"time": "09:00"}, {"time": "09:00", "blue": 10}]},
            blocking=True,
        )


async def test_program_errors_have_own_translation_keys(hass: HomeAssistant, prod, lamp):
    """Rejected programs use a translation key per reason instead of an English detail in a translated message."""
    with pytest.raises(HomeAssistantError) as twice:
        await hass.services.async_call(
            DOMAIN,
            "set_pro_program",
            {"entity_id": LIGHT, "points": [{"time": "09:00"}, {"time": "09:00", "blue": 10}]},
            blocking=True,
        )
    assert twice.value.translation_key == "pro_time_twice"
    assert not twice.value.translation_placeholders
    with pytest.raises(HomeAssistantError) as too_many:
        await prod.runtime_data.async_set_timed_effects([EffectWindow(0, 60, 1, tuple(range(7)))] * 8)
    assert too_many.value.translation_key == "too_many_windows"
    assert too_many.value.translation_placeholders == {"max": "7"}


def test_every_protocol_error_reason_is_translated():
    """Each reason a ProtocolError can carry must exist as an exception message in every language."""
    source = (ROOT / "custom_components/fluvalble/protocol.py").read_text(encoding="utf-8")
    reasons = set(re.findall(r'raise ProtocolError\(\s*f?"[^"]*",\s*"(\w+)"', source))
    assert {"pro_time_twice", "too_many_windows", "auto_bad_ramp", "auto_program_not_supported"} <= reasons
    for path in [ROOT / "custom_components/fluvalble/strings.json", *TRANSLATIONS.glob("*.json")]:
        exceptions = json.loads(path.read_text(encoding="utf-8"))["exceptions"]
        assert reasons <= set(exceptions), path.name


async def test_late_confirmation_after_program(hass: HomeAssistant, prod, lamp):
    """Nach dem Speichern eines Programms antwortet die Lampe erst auf die zweite Abfrage – kein Fehler."""
    lamp.late = 1
    await hass.services.async_call(
        DOMAIN,
        "set_pro_program",
        {"entity_id": LIGHT, "points": [{"time": "09:00"}, {"time": "10:00", "blue": 50}], "activate": False},
        blocking=True,
    )
    assert lamp.pro is not None and lamp.pro[0] == 2


async def test_pro_mode_shows_program(hass: HomeAssistant, prod, lamp, freezer: FrozenDateTimeFactory):
    """Im Profi-Modus zeigt das Licht, was das Programm gerade spielt."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2030-10-07 07:30:00+00:00")  # 09:30 Ortszeit, nach der echten Uhr (Minutentakt fällig)
    await hass.services.async_call(
        DOMAIN,
        "set_pro_program",
        {
            "entity_id": LIGHT,
            "points": [{"time": "09:00"}, {"time": "10:00", "blue": 60, "cyan": 40}, {"time": "19:00"}],
        },
        blocking=True,
    )
    state = hass.states.get(LIGHT)
    assert state.state == "on" and state.attributes["channels"]["blue"] == 30
    assert state.attributes["channels"]["cyan"] == 20
    # Die Regler zeigen dasselbe wie das Licht, nicht die alte Handmischung
    assert hass.states.get(NUM["blue"]).state == "30" and hass.states.get(NUM["cyan"]).state == "20"
    await tick(hass, freezer, 60 * 60 * 10 + 5)  # 19:30:05 → nach dem letzten Punkt dunkel
    assert hass.states.get(LIGHT).state == "off"
    assert hass.states.get(NUM["blue"]).state == "0"


async def test_slider_leaves_pro_mode_from_shown_levels(
    hass: HomeAssistant, prod, lamp, freezer: FrozenDateTimeFactory
):
    """Regler im Profi-Modus bewegen: Hand-Modus, die übrigen Kanäle übernehmen den angezeigten Stand."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2030-10-07 07:30:00+00:00")  # 09:30 Ortszeit
    await hass.services.async_call(
        DOMAIN,
        "set_pro_program",
        {
            "entity_id": LIGHT,
            "points": [{"time": "09:00"}, {"time": "10:00", "blue": 60, "cyan": 40}, {"time": "19:00"}],
        },
        blocking=True,
    )
    await hass.services.async_call("number", "set_value", {"entity_id": NUM["blue"], "value": 50}, blocking=True)
    assert lamp.mode == 0 and lamp.channels == [0, 20, 50, 0, 0]
    assert hass.states.get(NUM["cyan"]).state == "20"


@pytest.mark.parametrize(
    ("domain", "service", "data", "expected"),
    [
        # only brightness: the mix the program shows, brighter (not the old manual mix)
        ("light", "turn_on", {"brightness": 255}, [0, 67, 100, 0, 0]),
        # only colour: the brightness shown (30 %) stays
        ("light", "turn_on", {"rgb_color": [0, 0, 255]}, None),
        # set_channels: channels not named keep the shown values, like the sliders
        (DOMAIN, "set_channels", {"blue": 50}, [0, 20, 50, 0, 0]),
        # transition: the first step lies between the shown mix and the target
        ("light", "turn_on", {"brightness": 255, "transition": 4}, [0, 44, 65, 0, 0]),
    ],
)
async def test_light_leaves_pro_mode_from_shown_levels(
    hass: HomeAssistant, prod, lamp, freezer: FrozenDateTimeFactory, domain, service, data, expected
):
    """Light commands in professional mode start from what the light shows, like the sliders."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2030-10-07 07:30:00+00:00")  # 09:30 local: blue 30, cyan 20
    await hass.services.async_call(
        DOMAIN,
        "set_pro_program",
        {
            "entity_id": LIGHT,
            "points": [{"time": "09:00"}, {"time": "10:00", "blue": 60, "cyan": 40}, {"time": "19:00"}],
        },
        blocking=True,
    )
    assert hass.states.get(LIGHT).attributes["brightness"] == 76  # 30 %
    await call(hass, domain, service, LIGHT, **data)
    assert lamp.mode == 0
    if expected is None:
        assert max(lamp.channels) == 30
    else:
        assert lamp.channels == expected


async def test_weather_effect_ends_after_restart(hass: HomeAssistant, prod, lamp: FakeLamp, freezer):
    """A weather effect is temporary: a restart while it runs must not turn it into a lasting wish."""
    hass.states.async_set("weather.station", "cloudy", {})
    result = await hass.config_entries.options.async_init(prod.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"keep_connected": True, "weather_entity": "weather.station"}
    )
    await hass.async_block_till_done()
    await call(hass, "select", "select_option", f"select.{P}_weather_effects", option="storm")
    await call(hass, "number", "set_value", f"number.{P}_weather_effect_minutes", value=5)
    hass.states.async_set("weather.station", "lightning", {})
    await hass.async_block_till_done()
    assert lamp.effect == 1
    await tick(hass, freezer, 60)
    # Home Assistant restarts while the storm effect runs (4 of 5 minutes left).
    await hass.config_entries.async_unload(prod.entry_id)
    await tick(hass, freezer, 5)
    assert await hass.config_entries.async_setup(prod.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 30)
    assert lamp.effect == 1  # still within its time
    await tick(hass, freezer, 4 * 60)
    assert lamp.effect == 0 and lamp.channels == [22, 77, 100, 66, 44]  # ended, back to the mix
    # Power cut later: "hold state" brings back the mix, never the lightning.
    lamp.effect = 1
    await tick(hass, freezer, 120)
    assert lamp.effect == 0


async def test_weather_effect_expired_during_restart(hass: HomeAssistant, prod, lamp: FakeLamp, freezer):
    """Home Assistant was down longer than the effect: it ends right after the start."""
    hass.states.async_set("weather.station", "cloudy", {})
    result = await hass.config_entries.options.async_init(prod.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"keep_connected": True, "weather_entity": "weather.station"}
    )
    await hass.async_block_till_done()
    await call(hass, "select", "select_option", f"select.{P}_weather_effects", option="storm")
    hass.states.async_set("weather.station", "lightning", {})
    await hass.async_block_till_done()
    assert lamp.effect == 1
    await hass.config_entries.async_unload(prod.entry_id)
    await tick(hass, freezer, 3600)
    assert await hass.config_entries.async_setup(prod.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 30)
    assert lamp.effect == 0 and lamp.channels == [22, 77, 100, 66, 44]


async def test_stored_weather_effect_unreadable_is_ignored(hass: HomeAssistant, prod):
    c = prod.runtime_data
    for running in (
        {"effect": 1, "until": "soon"},
        {"effect": 99, "until": "2030-01-01T00:00:00+00:00"},
        {"effect": True, "until": "2030-01-01T00:00:00+00:00"},
        {"effect": 1, "until": "2030-01-01T00:00:00"},  # no time zone
        {"effect": 1, "until": "2030-02-30T00:00:00+00:00"},  # no such day
        "x",
    ):
        c._resume_weather_effect(running)
    assert c._fx_effect == 0 and c._fx_cancel is None


async def _storm(hass: HomeAssistant, prod) -> None:
    hass.states.async_set("weather.station", "cloudy", {})
    result = await hass.config_entries.options.async_init(prod.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"keep_connected": True, "weather_entity": "weather.station"}
    )
    await hass.async_block_till_done()
    await call(hass, "select", "select_option", f"select.{P}_weather_effects", option="storm")
    await call(hass, "number", "set_value", f"number.{P}_weather_effect_minutes", value=5)


async def test_weather_effect_not_taken_is_not_kept(hass: HomeAssistant, prod, lamp: FakeLamp, freezer):
    """The lamp does not take the weather effect: it must not stay behind as a lasting wish for "hold state"."""
    await _storm(hass, prod)
    lamp.ignore = 2
    hass.states.async_set("weather.station", "lightning", {})
    await hass.async_block_till_done()
    assert lamp.effect == 0
    assert prod.runtime_data.desired.effect == 0
    await tick(hass, freezer, 120)
    assert lamp.effect == 0


async def test_weather_effect_end_keeps_light_off(hass: HomeAssistant, prod, lamp: FakeLamp, freezer):
    """Turned off during the weather effect: its end must not switch the light back on."""
    await _storm(hass, prod)
    hass.states.async_set("weather.station", "lightning", {})
    await hass.async_block_till_done()
    assert lamp.effect == 1
    await call(hass, "light", "turn_off", LIGHT)
    await tick(hass, freezer, 5 * 60 + 1)
    assert lamp.power is False
    assert prod.runtime_data.desired.effect == 0  # no leftover that "hold state" would bring back later


async def test_weather_effect_end_after_mode_change(hass: HomeAssistant, prod, lamp: FakeLamp, freezer):
    """Switched to automatic during the weather effect: its end leaves the mode alone."""
    await _storm(hass, prod)
    hass.states.async_set("weather.station", "lightning", {})
    await hass.async_block_till_done()
    await call(hass, "select", "select_option", MODE, option="automatic")
    mode = lamp.mode
    await tick(hass, freezer, 5 * 60 + 1)
    assert lamp.mode == mode != 0
    assert prod.runtime_data.desired.effect == 0


async def test_weather_start_failure_keeps_user_change(hass: HomeAssistant, prod, lamp: FakeLamp):
    """A failed weather start only takes back its own effect, not a mode the user chose meanwhile."""
    from custom_components.fluvalble.coordinator import FluvalCoordinator

    async def fail(self, effect: int) -> None:
        self.desired.mode, self.desired.power, self.desired.effect = "manual", True, effect
        self.desired.mode = "professional"  # the user picks a mode while the weather command waits
        raise HomeAssistantError("not confirmed")

    await _storm(hass, prod)  # reloads the entry: new coordinator
    c = prod.runtime_data
    with patch.object(FluvalCoordinator, "async_set_effect", fail):
        hass.states.async_set("weather.station", "lightning", {})
        await hass.async_block_till_done()
    assert c.desired.mode == "professional" and c.desired.effect == 0


async def test_stored_weather_effect_out_of_range(hass: HomeAssistant, prod):
    """Absurd end times never break the start and never make the effect last longer than its minutes."""
    from homeassistant.util import dt as dt_util

    c = prod.runtime_data
    c._resume_weather_effect({"effect": 1, "until": "0001-01-01T00:00:00+00:00"})
    assert c._fx_until is not None and c._fx_until <= dt_util.utcnow()
    c._fx_cancel()
    c._resume_weather_effect({"effect": 1, "until": "9999-12-31T23:59:59+00:00"})
    assert c._fx_until <= dt_util.utcnow() + timedelta(minutes=c.weather_fx_minutes)
    c._fx_cancel()


async def test_error_details_are_english(hass: HomeAssistant, registered, lamp: FakeLamp):
    """The detail inside a translated error (and the attribute last_error) was German in every language."""
    lamp.in_range = False
    assert await hass.config_entries.async_setup(registered.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError) as not_in_range:
        await hass.data["entity_components"]["number"].get_entity(NUM["blue"]).async_set_native_value(10)
    assert not_in_range.value.translation_placeholders == {"error": "no Bluetooth adapter or proxy sees the lamp"}
    assert hass.states.get(REACH).attributes["last_error"] == "no Bluetooth adapter or proxy sees the lamp"
    lamp.in_range = True
    await registered.runtime_data.async_refresh()
    await hass.async_block_till_done()
    lamp.silent = True
    with pytest.raises(HomeAssistantError) as silent:
        await set_value(hass, "blue", 50)
    assert silent.value.translation_placeholders == {"error": "the lamp did not report its state"}
    lamp.silent = False
    lamp.ignore = 2
    with pytest.raises(HomeAssistantError) as refused:
        await set_value(hass, "blue", 60)
    assert refused.value.translation_key == "not_confirmed"
    assert refused.value.translation_placeholders == {"state": f"manual on {'/'.join(map(str, lamp.channels))}"}


def test_log_texts_are_english():
    """Diagnostics log, warnings and errors end up in bug reports (debug lines are for developers)."""
    german = ("Profil ", "gespeichert", "Lampe", "Wetter", "nicht", "Eintrag", "Neu ", "Zustand", "Effekte")
    checked = 0
    for source in (ROOT / "custom_components/fluvalble").glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args):
                continue
            if node.func.attr in ("note", "info", "warning", "error", "exception"):
                text = ast.unparse(node.args[0])
                assert text.isascii() and not any(word in text for word in german), text
                checked += 1
    assert checked >= 20


def test_last_contact_is_not_recorded():
    """It changes with every poll (30 s); recorded, each one would be a new attribute row in the database."""
    assert "last_contact" in FluvalReachable._unrecorded_attributes


async def test_fade_continues_after_restart(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    """A long evening fade and Home Assistant restarts halfway: the light still goes off, not dim all night."""
    await call(hass, "light", "turn_off", LIGHT, transition=3600)
    for _ in range(50):
        await tick(hass, freezer, 37)
    halfway = lamp.channels[2]
    assert 40 < halfway < 60
    assert await hass.config_entries.async_reload(prod.entry_id)
    await hass.async_block_till_done()
    assert halfway - 5 < lamp.channels[2] <= halfway
    for _ in range(60):
        await tick(hass, freezer, 40)
    assert not any(lamp.channels) and lamp.power is False
    await call(hass, "light", "turn_on", LIGHT)
    assert lamp.channels == [22, 77, 100, 66, 44]
    await tick(hass, freezer, 3600)
    assert lamp.channels == [22, 77, 100, 66, 44]


async def test_fade_over_while_restarting(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    await call(hass, "light", "turn_off", LIGHT, transition=600)
    assert await hass.config_entries.async_unload(prod.entry_id)
    freezer.tick(3600)
    assert await hass.config_entries.async_setup(prod.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 1)
    assert not any(lamp.channels) and lamp.power is False


async def test_mode_change_ends_stored_fade(hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory):
    """Another command ends the fade for good, also for the next start."""
    await call(hass, "light", "turn_off", LIGHT, transition=600)
    await call(hass, "select", "select_option", MODE, option="professional")
    assert await hass.config_entries.async_reload(prod.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 700)
    assert hass.states.get(MODE).state == "professional" and lamp.power is True


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        {},
        {"levels": [1], "until": "2026-01-01T00:00:00+00:00"},
        {"levels": [1] * 5},
        {"levels": [1] * 5, "start": [1] * 5},
    ],
)
async def test_broken_fade_data_is_ignored(hass: HomeAssistant, prod, bad: object):
    assert prod.runtime_data._stored_fade(bad) is None


@pytest.mark.parametrize("hold", [True, False])
async def test_fade_end_missed_is_made_up_for(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory, hold: bool
):
    """The lamp is away for the last steps of a sunset: it goes off as soon as it is back."""
    prod.runtime_data.set_hold(hold)
    await call(hass, "light", "turn_off", LIGHT, transition=20)
    for _ in range(5):
        await tick(hass, freezer, 2)
    lamp.offline = True
    lamp.client.drop()
    for _ in range(8):
        await tick(hass, freezer, 2)
    lamp.offline = False
    for _ in range(30):
        await tick(hass, freezer, 60)
    assert lamp.power is False


@pytest.mark.parametrize("change", ["mix", "off", "professional"])
async def test_change_in_app_beats_stored_fade(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory, change: str
):
    prod.runtime_data.set_hold(False)
    await call(hass, "light", "turn_off", LIGHT, transition=600)
    assert await hass.config_entries.async_unload(prod.entry_id)
    if change == "mix":
        lamp.channels = [0, 0, 50, 0, 0]
    elif change == "off":
        lamp.power = False
    else:
        lamp.mode = 2
    kept = (lamp.mode, lamp.power, list(lamp.channels))
    assert await hass.config_entries.async_setup(prod.entry_id)
    await hass.async_block_till_done()
    for _ in range(4):
        await tick(hass, freezer, 200)
    assert (lamp.mode, lamp.power, list(lamp.channels)) == kept


async def test_remove_while_connecting(
    hass: HomeAssistant, prod, lamp: FakeLamp, freezer: FrozenDateTimeFactory, hass_storage
):
    """HA waits 10 s at most; a connection attempt over a proxy that fails later must not bring the repair back."""
    await lamp.client.disconnect()
    lamp.offline = True
    for _ in range(14):
        await tick(hass, freezer, 300)
    issue = (DOMAIN, f"unreachable_{ENTRY_ID}")
    assert issue in ir.async_get(hass).issues
    coordinator = prod.runtime_data
    started, answer = asyncio.Event(), asyncio.Event()

    async def slow(*_args, **_kwargs):
        started.set()
        await answer.wait()
        raise FluvalError("no slot")

    with patch.object(coordinator.link, "_connect", slow):
        prod.async_create_task(hass, coordinator.async_refresh(), "connect")
        await started.wait()
        removal = hass.async_create_background_task(hass.config_entries.async_remove(ENTRY_ID), "remove")
        for _ in range(50):
            await asyncio.sleep(0)
        freezer.tick(11)
        for _ in range(50):
            await asyncio.sleep(0)
        assert removal.done()
        answer.set()
        await hass.async_block_till_done()
    await tick(hass, freezer, 60)
    assert issue not in ir.async_get(hass).issues
    assert f"{DOMAIN}.{ENTRY_ID}" not in hass_storage
