"""Config flow, options and the websocket session against a plain HA light."""

import asyncio
import base64
import contextlib
import io
import os
import threading
import time
import zipfile
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from homeassistant import config_entries
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.music_reactive import drivers, session
from custom_components.music_reactive.colour import Frame
from custom_components.music_reactive.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.music_reactive.songs import Export, Imported, Piece, write_song
from custom_components.music_reactive.store import get_store

from .test_songs import _song

LIGHT = "light.desk"


@pytest.fixture
async def light(hass: HomeAssistant):
    # load HA's light component first, so it doesn't replace the fake services below
    assert await async_setup_component(hass, "light", {})
    hass.states.async_set(
        LIGHT, "on", {"supported_color_modes": ["hs"], "brightness": 100, "friendly_name": "Desk"}
    )
    on: list[ServiceCall] = []
    off: list[ServiceCall] = []

    async def turn_on(call: ServiceCall) -> None:
        # behave like a real light: the state follows the command
        on.append(call)
        attrs = dict(hass.states.get(LIGHT).attributes)
        attrs["brightness"] = call.data.get("brightness", attrs.get("brightness"))
        hass.states.async_set(LIGHT, "on", attrs)

    async def turn_off(call: ServiceCall) -> None:
        off.append(call)

    hass.services.async_register("light", "turn_on", turn_on)
    hass.services.async_register("light", "turn_off", turn_off)
    return on, off


async def _setup(hass, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"light": LIGHT},
        options={**DEFAULT_OPTIONS, **(options or {})},
        unique_id=LIGHT,
        title="Desk",
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    return entry


async def test_config_flow_creates_entry_with_defaults(hass, light):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"light": LIGHT})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Desk"
    assert result["options"] == DEFAULT_OPTIONS

    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    again = await hass.config_entries.flow.async_configure(again["flow_id"], {"light": LIGHT})
    assert again["type"] is FlowResultType.ABORT


async def test_options_flow_validates_brightness(hass, light):
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    bad = {**DEFAULT_OPTIONS, "min_brightness": 60, "max_brightness": 40}
    result = await hass.config_entries.options.async_configure(result["flow_id"], bad)
    assert result["errors"] == {"max_brightness": "max_below_min"}
    good = {**DEFAULT_OPTIONS, "mode": "frequency", "cycle": 30.0, "color": [0.0, 128.0, 255.0]}
    result = await hass.config_entries.options.async_configure(result["flow_id"], good)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["mode"] == "frequency"
    assert entry.options["cycle"] == 30
    assert entry.options["color"] == [0, 128, 255]
    assert hass.states.get("select.music_reactive_desk_colour_mode").state == "frequency"


async def test_entry_from_0_1_0_still_loads_and_drops_the_music_mode_option(hass, light):
    entry = await _setup(hass, {"music_mode": True})
    assert entry.state is config_entries.ConfigEntryState.LOADED
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], DEFAULT_OPTIONS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "music_mode" not in entry.options


async def test_session_drives_and_restores_light(hass, light, hass_ws_client):
    on, _off = light
    await _setup(hass, {"mode": "frequency", "min_brightness": 0})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start", "client_name": "test"})
    msg = await ws.receive_json()
    assert msg["success"]
    assert msg["result"]["lights"] == [LIGHT]

    await ws.send_json(
        {"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0, "f": 0.5, "b": True}
    )
    for _ in range(20):
        await asyncio.sleep(0.01)
        await hass.async_block_till_done()
        if on:
            break
    assert on[0].data["hs_color"] == (140.0, 100.0)
    assert on[0].data["brightness"] == 255
    assert hass.states.get("binary_sensor.music_reactive_desk_music_session_active").state == "on"

    await ws.send_json({"id": 3, "type": "music_reactive/stop", "session_id": 1})
    msg = await ws.receive_json()
    assert msg["id"] == 3 and msg["success"]
    await hass.async_block_till_done()
    # restore = reproduce the captured state: on, brightness 100
    assert on[-1].data.get("brightness") == 100
    assert hass.states.get("binary_sensor.music_reactive_desk_music_session_active").state == "off"

    await ws.send_json({"id": 4, "type": "music_reactive/frame", "session_id": 1, "i": 0.5})
    msg = await ws.receive_json()
    assert msg["error"]["code"] == "no_session"


async def test_disabled_light_is_not_driven(hass, light, hass_ws_client):
    on, _ = light
    await _setup(hass, {"enabled": False})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    msg = await ws.receive_json()
    assert msg["result"]["lights"] == []
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    assert not on


async def test_disconnect_restores(hass, light, hass_ws_client):
    on, _ = light
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 0.5})
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    sent = len(on)
    await ws.close()
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    assert len(on) > sent
    assert hass.data[DOMAIN]["session"] is None


async def test_new_session_replaces_old(hass, light, hass_ws_client):
    await _setup(hass)
    ws1 = await hass_ws_client(hass)
    ws2 = await hass_ws_client(hass)
    await ws1.send_json({"id": 1, "type": "music_reactive/start"})
    await ws1.receive_json()
    await ws2.send_json({"id": 1, "type": "music_reactive/start"})
    await ws2.receive_json()
    msg = await ws1.receive_json()
    assert msg["type"] == "event" and msg["event"] == {"ended": "replaced"}


async def test_follow_music_off_restores_at_once(hass, light, hass_ws_client):
    on, _ = light
    entry = await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    for _ in range(20):
        await asyncio.sleep(0.01)
        await hass.async_block_till_done()
        if on:
            break
    assert on[-1].data["brightness"] == 255

    # no further frames: switching Follow music off must still restore the light
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.music_reactive_desk_follow_music"}, blocking=True
    )
    await hass.async_block_till_done()
    assert entry.options["enabled"] is False
    assert on[-1].data["brightness"] == 100
    assert hass.states.get("binary_sensor.music_reactive_desk_music_session_active").state == "off"


async def test_rate_setting_applies_during_a_session(hass, light, hass_ws_client):
    entry = await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.05)
    sensor = "binary_sensor.music_reactive_desk_music_session_active"
    assert hass.states.get(sensor).attributes["max_updates_per_second"] == 5
    hass.config_entries.async_update_entry(entry, options={**entry.options, "max_rate": 1})
    await hass.async_block_till_done()
    assert hass.states.get(sensor).attributes["max_updates_per_second"] == 1


async def test_restore_waits_for_in_flight_command(hass, hass_ws_client):
    """A slow light: the restore must land after the last music command, never before it."""
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"], "brightness": 100})
    order: list[int] = []

    async def slow_turn_on(call: ServiceCall) -> None:
        if call.data.get("brightness") != 100:
            await asyncio.sleep(0.3)
        order.append(call.data.get("brightness"))
        attrs = dict(hass.states.get(LIGHT).attributes)
        attrs["brightness"] = call.data.get("brightness")
        hass.states.async_set(LIGHT, "on", attrs)

    assert await async_setup_component(hass, "light", {})
    hass.services.async_register("light", "turn_on", slow_turn_on)
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.05)  # the music command is now in flight
    await ws.send_json({"id": 3, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert order == [255, 100]


async def _slow_light(hass) -> None:
    """A light whose music commands take 0.3 s to land."""

    async def slow_turn_on(call: ServiceCall) -> None:
        if call.data.get("brightness") != 100:
            await asyncio.sleep(0.3)
        attrs = dict(hass.states.get(LIGHT).attributes)
        attrs["brightness"] = call.data.get("brightness")
        hass.states.async_set(LIGHT, "on", attrs)

    assert await async_setup_component(hass, "light", {})
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"], "brightness": 100})
    hass.services.async_register("light", "turn_on", slow_turn_on)


async def test_quick_reconnect_keeps_the_original_state(hass, hass_ws_client):
    """A new session must not record the old session's music colour as the state to restore."""
    await _slow_light(hass)
    await _setup(hass)
    ws1 = await hass_ws_client(hass)
    ws2 = await hass_ws_client(hass)
    await ws1.send_json({"id": 1, "type": "music_reactive/start"})
    await ws1.receive_json()
    await ws1.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.4)
    assert hass.states.get(LIGHT).attributes["brightness"] == 255
    await ws1.send_json({"id": 3, "type": "music_reactive/frame", "session_id": 1, "i": 0.9})
    await asyncio.sleep(0.2)  # a second music command is now in flight

    await ws2.send_json({"id": 1, "type": "music_reactive/start"})
    await ws2.receive_json()
    await ws2.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(1.0)
    await ws2.send_json({"id": 3, "type": "music_reactive/stop", "session_id": 1})
    await ws2.receive_json()
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).attributes["brightness"] == 100


async def test_follow_music_off_and_on_keeps_the_original_state(hass, hass_ws_client):
    await _slow_light(hass)
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.4)
    await ws.send_json({"id": 3, "type": "music_reactive/frame", "session_id": 1, "i": 0.9})
    await asyncio.sleep(0.2)
    switch = {"entity_id": "switch.music_reactive_desk_follow_music"}
    await hass.services.async_call("switch", "turn_off", switch, blocking=True)
    await hass.services.async_call("switch", "turn_on", switch, blocking=True)
    await asyncio.sleep(1.0)
    await ws.send_json({"id": 4, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).attributes["brightness"] == 100


async def _late_light(hass) -> None:
    """A light behind a hub: commands return at once, HA sees the result 0.4 s later."""

    async def turn_on(call: ServiceCall) -> None:
        attrs = {**hass.states.get(LIGHT).attributes, "brightness": call.data.get("brightness")}
        asyncio.get_running_loop().call_later(0.4, hass.states.async_set, LIGHT, "on", attrs)

    assert await async_setup_component(hass, "light", {})
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"], "brightness": 100})
    hass.services.async_register("light", "turn_on", turn_on)


@pytest.mark.parametrize("toggles", [1, 2])
async def test_late_reports_do_not_replace_the_original_state(hass, hass_ws_client, toggles):
    await _late_light(hass)
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.6)
    assert hass.states.get(LIGHT).attributes["brightness"] == 255
    switch = {"entity_id": "switch.music_reactive_desk_follow_music"}
    for _ in range(toggles):
        await hass.services.async_call("switch", "turn_off", switch, blocking=True)
        await hass.services.async_call("switch", "turn_on", switch, blocking=True)
    await ws.send_json({"id": 3, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.6)
    await ws.send_json({"id": 4, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.6)
    assert hass.states.get(LIGHT).attributes["brightness"] == 100


@pytest.mark.parametrize("cause", ["ignored", "offline", "user"])
async def test_restore_is_checked_and_sent_again(hass, hass_ws_client, monkeypatch, cause):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.2)
    lost = 0

    async def turn_on(call: ServiceCall) -> None:
        nonlocal lost
        if call.data.get("brightness") == 100 and not lost:
            lost += 1  # the light never acts on the first restore
            return
        attrs = {**hass.states.get(LIGHT).attributes, "brightness": call.data.get("brightness")}
        hass.states.async_set(LIGHT, "on", attrs)

    assert await async_setup_component(hass, "light", {})
    normal = {"supported_color_modes": ["hs"], "brightness": 100}
    hass.states.async_set(LIGHT, "on", normal)
    hass.services.async_register("light", "turn_on", turn_on)
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.1)
    music = hass.states.get(LIGHT).attributes
    assert music["brightness"] == 255
    await ws.send_json({"id": 3, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.05)
    assert lost == 1
    if cause == "offline":
        hass.states.async_set(LIGHT, "unavailable")
        await asyncio.sleep(0.5)
        hass.states.async_set(LIGHT, "on", music)
    elif cause == "user":
        hass.states.async_set(LIGHT, "on", {**normal, "brightness": 30}, context=Context(user_id="someone"))
    await asyncio.sleep(0.7)
    assert hass.states.get(LIGHT).attributes["brightness"] == (30 if cause == "user" else 100)


class _EffectLight:
    """A light that behaves like Tuya Local's: an effect is a mode of its own, reported as hs.

    A colour sent while an effect runs is stored but does not end the effect. Turning the effect
    off goes to white, and an effect is ignored in a command that also changes the mode.
    """

    def __init__(self, hass: HomeAssistant, mode: str, on: bool = True) -> None:
        self.hass = hass
        self.mode, self.on, self.hs, self.brightness = mode, on, (10, 100), 255
        self.calls: list[dict] = []
        self.lose_effects = 0
        self.lose_offs = 0
        self.write()

    async def setup(self) -> None:
        assert await async_setup_component(self.hass, "light", {})
        self.hass.services.async_register("light", "turn_on", self.turn_on)
        self.hass.services.async_register("light", "turn_off", self.turn_off)

    def write(self) -> None:
        attrs = {"supported_color_modes": ["color_temp", "hs"], "effect_list": ["Scene", "Music", "off"]}
        if self.on:
            attrs["color_mode"] = "color_temp" if self.mode == "color_temp" else "hs"
            attrs["effect"] = self.mode if self.mode in ("Scene", "Music") else "off"
            attrs["hs_color"], attrs["brightness"] = self.hs, self.brightness
        self.hass.states.async_set(LIGHT, "on" if self.on else "off", attrs)

    async def turn_on(self, call: ServiceCall) -> None:
        self.calls.append(dict(call.data))
        effect = call.data.get("effect")
        if effect in ("Scene", "Music") and self.lose_effects:
            self.lose_effects -= 1
            return
        if effect == "off" and self.lose_offs:
            self.lose_offs -= 1
            return
        self.on = True
        self.brightness = call.data.get("brightness", self.brightness)
        if "hs_color" in call.data:
            self.hs = call.data["hs_color"]
        if "hs_color" in call.data and self.mode == "color_temp":
            self.mode = "hs"
        elif effect == "off" and self.mode in ("Scene", "Music"):
            self.mode = "color_temp"
        elif effect not in (None, "off"):
            self.mode = effect
        self.write()

    async def turn_off(self, call: ServiceCall) -> None:
        self.on = False
        self.write()


@pytest.fixture(autouse=True)
def _send_every_update(monkeypatch):
    """Send unchanged levels too, so that a command that should not be sent always shows up."""
    monkeypatch.setattr(drivers, "REFRESH", 0)


async def _play(hass, ws, first_id: int, frames: int) -> None:
    for n in range(frames):
        await ws.send_json({"id": first_id + n, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
        await asyncio.sleep(0.05)
    await hass.async_block_till_done()


@pytest.mark.parametrize("effect", ["Scene", "Music"])
async def test_effect_ends_for_the_music_and_is_put_back(hass, hass_ws_client, monkeypatch, effect):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.2)
    light = _EffectLight(hass, effect)
    await light.setup()
    await _setup(hass, {"max_rate": 10, "mode": "static", "color": [0, 0, 255]})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await _play(hass, ws, 2, 10)
    assert light.mode == "hs"
    assert light.hs == (240.0, 100.0)
    assert [c for c in light.calls if c.get("effect") == "off"] == [{"entity_id": LIGHT, "effect": "off"}]
    light.lose_effects = 1  # the light misses the first restore
    await ws.send_json({"id": 50, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.5)
    assert light.lose_effects == 0
    assert light.mode == effect


async def test_a_steady_sound_needs_few_commands(hass, light, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "REFRESH", 5.0)
    on, _ = light
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await _play(hass, ws, 2, 20)
    assert 1 <= len(on) <= 2


async def test_a_light_that_only_dims_gets_no_colour(hass, light, hass_ws_client):
    on, _off = light
    dims = {"supported_color_modes": ["brightness"], "color_mode": "brightness", "brightness": 100}
    hass.states.async_set(LIGHT, "on", dims)
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await _play(hass, ws, 2, 10)
    assert on[-1].data["brightness"] == 255
    await ws.send_json({"id": 50, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await hass.async_block_till_done()
    assert on[-1].data["brightness"] == 100
    assert not any("hs_color" in call.data for call in on)


async def test_effect_is_ended_again_if_the_light_missed_it(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "EFFECT_RETRY", 0.2)
    monkeypatch.setattr(drivers, "REFRESH", 5.0)  # it must not wait for the next refresh
    light = _EffectLight(hass, "Scene")
    light.lose_offs = 1
    await light.setup()
    await _setup(hass, {"max_rate": 10})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await _play(hass, ws, 2, 20)
    assert light.mode == "hs"
    assert light.calls.count({"entity_id": LIGHT, "effect": "off"}) == 2


async def test_lost_restore_is_noticed_when_only_the_colour_differs(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.2)
    lost = 0

    async def turn_on(call: ServiceCall) -> None:
        nonlocal lost
        if call.data["hs_color"] == (240, 100) and not lost:
            lost += 1
            return
        attrs = {**hass.states.get(LIGHT).attributes, "hs_color": call.data["hs_color"]}
        hass.states.async_set(LIGHT, "on", attrs)

    assert await async_setup_component(hass, "light", {})
    blue = {"supported_color_modes": ["hs"], "color_mode": "hs", "hs_color": (240, 100), "brightness": 255}
    hass.states.async_set(LIGHT, "on", blue)
    hass.services.async_register("light", "turn_on", turn_on)
    await _setup(hass, {"mode": "static", "color": [255, 0, 0]})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await _play(hass, ws, 2, 2)
    assert hass.states.get(LIGHT).attributes["hs_color"] == (0.0, 100.0)
    await ws.send_json({"id": 50, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.5)
    assert lost == 1
    assert hass.states.get(LIGHT).attributes["hs_color"] == (240, 100)


@pytest.mark.parametrize(
    ("now", "before", "same"),
    [
        ((359, 100), (1, 100), True),  # round the wheel
        ((200, 2), (20, 3), True),  # both nearly white
        ((0, 100), (240, 100), False),
        ((120, 100), (120, 60), False),
        (None, (120, 60), False),
        ((120, 60), None, True),  # nothing was captured, so nothing to compare
    ],
)
def test_same_colour(now, before, same):
    assert drivers._same_colour(now, before) is same


async def test_light_turned_off_between_sessions_stays_off(hass, light, hass_ws_client):
    on, off = light
    await _setup(hass)
    ws = await hass_ws_client(hass)
    for start in (1, 4):
        await ws.send_json({"id": start, "type": "music_reactive/start"})
        await ws.receive_json()
        frame = {"type": "music_reactive/frame", "session_id": start, "i": 1.0}
        await ws.send_json({"id": start + 1, **frame})
        await asyncio.sleep(0.1)
        await ws.send_json({"id": start + 2, "type": "music_reactive/stop", "session_id": start})
        await ws.receive_json()
        await hass.async_block_till_done()
        if start == 1:
            assert on[-1].data["brightness"] == 100
            sent = len(on)
            hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["hs"]})  # the user
    assert len(on) == sent
    assert not off


class _LateLight:
    """A light behind a hub: HA shows what it does `delay` seconds later.

    Commands to turn it on take `slow` seconds to reach it, and do so even if the caller gives up. The
    next `lose` of them get lost. A new command ends a running fade. After the next `relapses` times it is
    turned off, it comes on again by itself.
    """

    def __init__(self, hass: HomeAssistant, on: bool = True, delay: float = 0.0) -> None:
        self.hass, self.on, self.brightness, self.delay = hass, on, 100, delay
        self.ignore_off = False
        self.slow = 0.0
        self.lose = 0
        self.relapses, self.relapse_after = 0, 0.05
        self.offs = 0
        self.fade: asyncio.TimerHandle | None = None
        self.commands = 0

    async def setup(self) -> None:
        assert await async_setup_component(self.hass, "light", {})
        self.hass.services.async_register("light", "turn_on", self.turn_on)
        self.hass.services.async_register("light", "turn_off", self.turn_off)
        self.report(self.on, self.brightness)

    def report(self, on: bool, brightness: int) -> None:
        attrs = {"supported_color_modes": ["hs"]} | ({"brightness": brightness} if on else {})
        self.hass.states.async_set(LIGHT, "on" if on else "off", attrs)

    def _changed(self) -> None:
        asyncio.get_running_loop().call_later(self.delay, self.report, self.on, self.brightness)

    async def turn_on(self, call: ServiceCall) -> None:
        if call.data.get("brightness_pct") == 0:
            return await self.turn_off(call)
        self.commands += 1
        if self.slow:
            self.hass.loop.call_later(self.slow, self._arrives, call.data)
            await asyncio.sleep(self.slow)
        else:
            self._arrives(call.data)

    def _arrives(self, data: dict) -> None:
        if self.lose:
            self.lose -= 1
            return
        if self.fade:
            self.fade.cancel()
        self.on, self.brightness = True, data.get("brightness", self.brightness)
        self._changed()

    async def turn_off(self, call: ServiceCall) -> None:
        self.offs += 1
        if not self.ignore_off:
            self.fade = self.hass.loop.call_later(call.data.get("transition", 0), self._off)

    def _off(self) -> None:
        self.on = False
        self._changed()
        if self.relapses:
            self.relapses -= 1
            self.hass.loop.call_later(self.relapse_after, self._arrives, {"brightness": 172})


def _register(hass: HomeAssistant) -> dict[str, dict]:
    """Put the light in a room with a floor and labels. Returns targets that include the light."""
    floor = fr.async_get(hass).async_create("Upstairs")
    labels = [lr.async_get(hass).async_create(name).label_id for name in ("Entity", "Device", "Area")]
    area = ar.async_get(hass).async_create("Office", floor_id=floor.floor_id, labels={labels[2]})
    owner = MockConfigEntry(domain="test")
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("test", "1")}
    )
    dr.async_get(hass).async_update_device(device.id, area_id=area.id, labels={labels[1]})
    entity = er.async_get(hass).async_get_or_create(
        "light", "test", "1", suggested_object_id="desk", device_id=device.id
    )
    assert entity.entity_id == LIGHT
    er.async_get(hass).async_update_entity(LIGHT, labels={labels[0]})
    hass.states.async_set("group.all", "on", {"entity_id": ["group.office", "group.all"]})
    hass.states.async_set("group.office", "on", {"entity_id": [LIGHT, "light.other"]})
    return {
        "entity": {"entity_id": LIGHT},
        "entities": {"entity_id": ["light.other", LIGHT]},
        "comma list": {"entity_id": f"light.other, {LIGHT}"},
        "all": {"entity_id": "all"},
        "group": {"entity_id": "group.office"},
        "nested group": {"entity_id": ["group.all"]},
        "device": {"device_id": device.id},
        "area": {"area_id": [area.id]},
        "floor": {"floor_id": floor.floor_id},
        "entity label": {"label_id": labels[0]},
        "device label": {"label_id": [labels[1]]},
        "area label": {"label_id": labels[2]},
    }


async def test_which_calls_are_for_the_light(hass):
    driver = drivers.GenericLightDriver(hass, LIGHT, 5)
    assert not driver._is_target({"area_id": "office"})  # not registered: only its name reaches it
    targets = _register(hass)
    for name, target in targets.items():
        assert driver._is_target(target), name
    other = ar.async_get(hass).async_create("Bedroom")
    for target in ({}, {"entity_id": f"{LIGHT}_2"}, {"area_id": other.id}, {"entity_id": None}):
        assert not driver._is_target(target), target
    # its own area counts, not its device's
    er.async_get(hass).async_update_entity(LIGHT, area_id=other.id, name="Desk")
    assert driver._is_target({"area_id": other.id})
    assert not driver._is_target(targets["area"])
    # HA leaves hidden lights out unless they are named
    er.async_get(hass).async_update_entity(LIGHT, hidden_by=er.RegistryEntryHider.USER)
    assert not driver._is_target({"area_id": other.id})
    assert driver._is_target(targets["entity"])


async def _start(hass, ws) -> None:
    await _setup(hass, {"max_rate": 10})
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()


async def _stop(hass, ws, msg_id: int) -> None:
    await ws.send_json({"id": msg_id, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await hass.async_block_till_done()


async def test_music_does_not_turn_a_light_on(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "ON_POLL", 0.05)
    monkeypatch.setattr(drivers, "ON_SETTLE", 0.2)
    light = _LateLight(hass, on=False)
    await light.setup()
    ws = await hass_ws_client(hass)
    await _start(hass, ws)
    await _play(hass, ws, 2, 10)
    assert not light.commands
    # someone turns it on: it joins, once it has shown its new look
    light.on, light.brightness = True, 40
    light.report(True, 100)
    hass.loop.call_later(0.1, light.report, True, 40)
    await _play(hass, ws, 20, 12)
    assert light.brightness == 255
    await _stop(hass, ws, 50)
    assert light.on and light.brightness == 40


async def test_light_that_stays_off_is_never_touched(hass, hass_ws_client):
    light = _LateLight(hass, on=False)
    await light.setup()
    ws = await hass_ws_client(hass)
    await _start(hass, ws)
    await _play(hass, ws, 2, 6)
    await _stop(hass, ws, 50)
    assert not light.on and not light.commands


@pytest.mark.parametrize("target", ["entity", "area", "group", "zero brightness"])
@pytest.mark.parametrize("then", ["ends at once", "ends later", "comes on again"])
async def test_light_turned_off_during_the_music_stays_off(hass, hass_ws_client, target, then):
    zero = target == "zero brightness"
    service, target = "turn_on" if zero else "turn_off", _register(hass)["entity" if zero else target]
    if zero:
        target = {**target, "brightness_pct": 0}
    light = _LateLight(hass, delay=0.5)
    await light.setup()
    ws = await hass_ws_client(hass)
    await _start(hass, ws)
    await _play(hass, ws, 2, 16)
    assert hass.states.get(LIGHT).attributes["brightness"] == 255
    await hass.services.async_call("light", service, target, blocking=True)
    sent = light.commands
    if then != "ends at once":
        await _play(hass, ws, 20, 16)
        assert hass.states.get(LIGHT).state == "off"
    if then == "comes on again":
        await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
        await _play(hass, ws, 40, 20)
        assert light.commands > sent + 1
    await _stop(hass, ws, 80)
    await asyncio.sleep(0.6)
    if then == "comes on again":
        assert light.on and light.brightness == 100
    else:
        assert not light.on
        assert light.commands == sent


async def test_music_goes_on_if_the_light_did_not_turn_off(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.3)
    light = _LateLight(hass)
    light.ignore_off = True
    await light.setup()
    ws = await hass_ws_client(hass)
    await _start(hass, ws)
    await _play(hass, ws, 2, 4)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    sent = light.commands
    await _play(hass, ws, 20, 4)
    assert light.commands == sent
    await _play(hass, ws, 30, 10)
    assert light.commands > sent
    await _stop(hass, ws, 50)
    assert light.brightness == 100


async def _started(hass, hass_ws_client, **kwargs):
    light = _LateLight(hass, **kwargs)
    await light.setup()
    ws = await hass_ws_client(hass)
    await _start(hass, ws)
    return light, ws


@pytest.mark.parametrize("on_again", [False, True])
async def test_turning_off_wins_from_a_command_on_its_way(hass, hass_ws_client, on_again):
    light, ws = await _started(hass, hass_ws_client)
    light.slow = 0.3
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await asyncio.sleep(0.1)
    assert light.commands == 1
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await asyncio.sleep(0.05)
    assert not light.on
    if on_again:
        await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    await asyncio.sleep(0.4)
    assert light.on is on_again
    await _stop(hass, ws, 50)


@pytest.mark.parametrize("relapses", [1, 2, 9])
@pytest.mark.parametrize("then", ["the music goes on", "the music ends", "a new session", "two new sessions"])
async def test_a_light_that_comes_on_again_by_itself_is_turned_off(
    hass, hass_ws_client, monkeypatch, relapses, then
):
    monkeypatch.setattr(drivers, "OFF_CHECK", 0.5)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    sent = light.commands
    light.relapses, light.relapse_after = relapses, 0.25
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    if then != "the music goes on":
        await _stop(hass, ws, 20)
    for n in {"a new session": [21], "two new sessions": [21, 31]}.get(then, []):
        await ws.send_json({"id": n, "type": "music_reactive/start"})
        while (answer := await ws.receive_json())["id"] != n:
            pass
        assert answer["success"]
        frame = {"id": n + 1, "type": "music_reactive/frame", "session_id": n, "i": 1.0}
        await ws.send_json(frame)
        await asyncio.sleep(0.05)
    await _wait_for(hass, lambda: light.offs == min(1 + relapses, 3), 5)
    await asyncio.sleep(1)
    assert light.commands == sent
    assert light.on is (relapses == 9)  # it doesn't try for ever
    assert light.offs == min(1 + relapses, 3)


async def test_checking_that_a_light_stays_off_does_not_cut_a_fade_short(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "OFF_CHECK", 0.1)
    light, ws = await _started(hass, hass_ws_client)
    light.slow = 0.5
    await ws.send_json({"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
    await _wait_for(hass, lambda: light.commands == 1)
    fade = {"entity_id": LIGHT, "transition": 1}
    await hass.services.async_call("light", "turn_off", fade, blocking=True)
    await asyncio.sleep(1.3)  # the command arrived after 0.5 s and ended the fade, which began again
    assert light.on and light.offs == 2
    await _wait_for(hass, lambda: not light.on, 2)


@pytest.mark.parametrize("who", ["someone", "someone long after the music"])
async def test_a_light_that_someone_turns_on_again_stays_on(hass, hass_ws_client, monkeypatch, who):
    monkeypatch.setattr(drivers, "OFF_CHECK", 0.3)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    if who != "someone":
        monkeypatch.setattr(drivers, "OFF_RACE", 0.3)
        await _stop(hass, ws, 20)
        await asyncio.sleep(0.4)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await asyncio.sleep(0.05)
    if who == "someone":
        await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    else:
        light.on = True  # at the wall
        light.report(True, 100)
    await asyncio.sleep(1.2)
    assert light.on and light.offs == 1


async def test_turning_off_wins_while_the_music_plays_on(hass, hass_ws_client):
    light, ws = await _started(hass, hass_ws_client, delay=0.3)
    await _play(hass, ws, 2, 12)
    light.slow = 0.4
    await _play(hass, ws, 20, 6)
    assert light.commands
    fade = {"entity_id": LIGHT, "transition": 0.1}
    await hass.services.async_call("light", "turn_off", fade, blocking=True)
    sent = light.commands
    await _play(hass, ws, 30, 40)
    assert not light.on
    assert light.commands == sent
    await _stop(hass, ws, 90)
    assert not light.on


async def test_turning_off_wins_from_a_restore_on_its_way(hass, hass_ws_client):
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    light.slow = 0.3
    await ws.send_json({"id": 50, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.1)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await asyncio.sleep(0.5)
    assert not light.on


async def test_an_old_off_report_does_not_bring_the_music_back(hass, hass_ws_client):
    """Off, on and off again in quick succession, while HA is still hearing about the first."""
    light, ws = await _started(hass, hass_ws_client, delay=0.5)
    await _play(hass, ws, 2, 14)
    for n, service in enumerate(("turn_off", "turn_on", "turn_off")):
        await hass.services.async_call("light", service, {"entity_id": LIGHT}, blocking=True)
        await _play(hass, ws, 20 + 10 * n, 4)
    await _play(hass, ws, 60, 24)
    assert not light.on


@pytest.mark.parametrize("how", ["wall switch", "new brightness"])
async def test_a_new_look_after_the_music_is_not_overwritten(hass, hass_ws_client, monkeypatch, how):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.05)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    await _stop(hass, ws, 20)
    await asyncio.sleep(0.3)  # the restore has been checked
    assert light.brightness == 100
    if how == "wall switch":
        light.report(False, 0)
        light.brightness = 40
        light.report(True, 40)
    else:
        turn_on = {"entity_id": LIGHT, "brightness": 40}
        await hass.services.async_call("light", "turn_on", turn_on, blocking=True)
    await hass.async_block_till_done()
    await ws.send_json({"id": 21, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 22, "type": "music_reactive/frame", "session_id": 21, "i": 1.0})
    await _wait_for(hass, lambda: light.brightness == 255, 4)
    await ws.send_json({"id": 23, "type": "music_reactive/stop", "session_id": 21})
    await ws.receive_json()
    await hass.async_block_till_done()
    assert light.brightness == 40


@pytest.mark.parametrize("stop", [False, True])
async def test_a_long_fade_to_off_is_not_interrupted(hass, hass_ws_client, monkeypatch, stop):
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.2)
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    fade = {"entity_id": LIGHT, "transition": 1}
    await hass.services.async_call("light", "turn_off", fade, blocking=True)
    sent = light.commands
    await _play(hass, ws, 20, 8)
    if stop:
        await _stop(hass, ws, 50)
        await asyncio.sleep(0.8)
    else:
        await _play(hass, ws, 40, 16)
    assert not light.on
    assert light.commands == sent


async def test_a_light_turned_on_after_the_music_keeps_its_new_look(hass, hass_ws_client):
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await _play(hass, ws, 10, 2)
    await _stop(hass, ws, 20)
    turn_on = {"entity_id": LIGHT, "brightness": 40}
    await hass.services.async_call("light", "turn_on", turn_on, blocking=True)
    await hass.async_block_till_done()
    await ws.send_json({"id": 21, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 22, "type": "music_reactive/frame", "session_id": 21, "i": 1.0})
    await _wait_for(hass, lambda: light.brightness == 255, 4)
    await ws.send_json({"id": 23, "type": "music_reactive/stop", "session_id": 21})
    await ws.receive_json()
    await hass.async_block_till_done()
    assert light.brightness == 40


async def test_light_turned_off_right_after_the_music_stays_off(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.3)
    monkeypatch.setattr(drivers, "RESTORE_SETTLE", 0.5)
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.8)
    listeners = hass.bus.async_listeners().get("call_service", 0)
    light, ws = await _started(hass, hass_ws_client, delay=0.5)
    await _play(hass, ws, 2, 16)
    await _stop(hass, ws, 50)
    await asyncio.sleep(0.2)
    assert light.brightness == 100
    assert hass.states.get(LIGHT).attributes["brightness"] == 255  # HA doesn't know yet
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await asyncio.sleep(1.2)
    assert not light.on
    assert await hass.config_entries.async_unload(hass.config_entries.async_entries(DOMAIN)[0].entry_id)
    await asyncio.sleep(0.6)  # it stops listening once the restore has been checked
    assert hass.bus.async_listeners().get("call_service", 0) == listeners


async def test_turning_off_wins_from_a_retry_when_the_music_restarts(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    monkeypatch.setattr(drivers, "STOP_GRACE", 0.1)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    light.lose = 1
    await _stop(hass, ws, 20)
    light.slow = 0.6
    sent = light.commands
    await asyncio.sleep(0.2)
    assert light.commands == sent + 1  # the second try is on its way
    light.slow = 0  # and slower than what follows
    await ws.send_json({"id": 21, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 22, "type": "music_reactive/frame", "session_id": 21, "i": 1.0})
    await asyncio.sleep(0.25)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await asyncio.sleep(0.6)
    assert not light.on


async def test_a_session_that_ends_at_once_does_not_give_up_the_restore(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    light.lose, light.slow = 1, 0.3
    await ws.send_json({"id": 20, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await ws.send_json({"id": 21, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 22, "type": "music_reactive/frame", "session_id": 21, "i": 1.0})
    await ws.send_json({"id": 23, "type": "music_reactive/stop", "session_id": 21})
    await ws.receive_json()
    await asyncio.sleep(1)
    assert light.brightness == 100


@pytest.mark.parametrize("restart", [False, True])
async def test_joining_does_not_interrupt_a_fade_to_off(hass, hass_ws_client, monkeypatch, restart):
    monkeypatch.setattr(drivers, "ON_POLL", 0.05)
    monkeypatch.setattr(drivers, "ON_SETTLE", 1.0)
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.2)
    light, ws = await _started(hass, hass_ws_client, on=False)
    await _play(hass, ws, 2, 2)
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    await _play(hass, ws, 10, 4)
    fade = {"entity_id": LIGHT, "transition": 2}
    await hass.services.async_call("light", "turn_off", fade, blocking=True)
    session = 1
    if restart:
        await _stop(hass, ws, 19)
        session = 20
        await ws.send_json({"id": 20, "type": "music_reactive/start"})
        await ws.receive_json()
    for n in range(21, 73):
        await ws.send_json({"id": n, "type": "music_reactive/frame", "session_id": session, "i": 1.0})
        await asyncio.sleep(0.05)
    assert not light.on
    assert light.commands == 1


@pytest.mark.parametrize("earlier_music", [False, True])
async def test_music_does_not_interrupt_a_fade_that_began_before_it(
    hass, hass_ws_client, monkeypatch, earlier_music
):
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.2)
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.05)
    monkeypatch.setattr(drivers, "RESTORE_SETTLE", 0.1)
    light = _LateLight(hass)
    await light.setup()
    ws = await hass_ws_client(hass)
    await _setup(hass)
    if earlier_music:
        await ws.send_json({"id": 1, "type": "music_reactive/start"})
        await ws.receive_json()
        await _play(hass, ws, 2, 4)
        await _stop(hass, ws, 9)
        await asyncio.sleep(0.4)  # its restore has been checked
    sent = light.commands
    fade = {"entity_id": LIGHT, "transition": 1}
    await hass.services.async_call("light", "turn_off", fade, blocking=True)
    await ws.send_json({"id": 10, "type": "music_reactive/start"})
    await ws.receive_json()
    for n in range(11, 41):
        await ws.send_json({"id": n, "type": "music_reactive/frame", "session_id": 10, "i": 1.0})
        await asyncio.sleep(0.05)
    assert not light.on
    assert light.commands == sent


async def test_a_light_that_did_not_turn_off_is_put_back(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.3)
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    light, ws = await _started(hass, hass_ws_client)
    light.ignore_off = True
    await _play(hass, ws, 2, 4)
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    await _play(hass, ws, 10, 4)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await _stop(hass, ws, 20)
    assert light.brightness == 255
    await asyncio.sleep(0.8)
    assert light.brightness == 100


@pytest.mark.parametrize("restore", ["done", "on its way"])
async def test_a_new_look_right_after_the_music_stays(hass, hass_ws_client, monkeypatch, restore):
    """Set by an automation or behind a slow hub, so HA can't tell who changed the light."""
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.2)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    if restore == "on its way":
        light.slow = 0.2
    await ws.send_json({"id": 20, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.1)
    turn_on = {"entity_id": LIGHT, "brightness": 40}
    await hass.services.async_call("light", "turn_on", turn_on, blocking=True)
    await asyncio.sleep(0.9)
    assert light.brightness == 40


async def test_sessions_do_not_pile_up_while_the_light_is_off(hass, hass_ws_client):
    _light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    await _stop(hass, ws, 9)
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    listeners = []
    for start in range(10, 60, 10):
        await ws.send_json({"id": start, "type": "music_reactive/start"})
        await ws.receive_json()
        await ws.send_json({"id": start + 1, "type": "music_reactive/frame", "session_id": start, "i": 1.0})
        await ws.send_json({"id": start + 2, "type": "music_reactive/stop", "session_id": start})
        await ws.receive_json()
        await hass.async_block_till_done()
        listeners.append(hass.bus.async_listeners().get("call_service", 0))
    driver, kept = hass.data[DOMAIN]["stopped"].popitem()[1], 0
    while driver := driver._previous:
        kept += 1
    assert kept <= 1
    assert listeners[-1] == listeners[1]


async def test_turning_another_light_off_does_not_pause_the_music(hass, hass_ws_client):
    light = _LateLight(hass)
    await light.setup()
    ws = await hass_ws_client(hass)
    await _start(hass, ws)
    await _play(hass, ws, 2, 4)
    light.ignore_off = True
    await hass.services.async_call("light", "turn_off", {"entity_id": f"{LIGHT}_2"}, blocking=True)
    sent = light.commands
    await _play(hass, ws, 20, 8)
    assert light.commands > sent


async def test_nothing_is_sent_while_the_light_is_unavailable(hass, light, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "ON_SETTLE", 0.1)
    on, _ = light
    await _setup(hass)
    normal = hass.states.get(LIGHT)
    ws = await hass_ws_client(hass)
    msg_id = 1

    async def frames(count: int) -> None:
        nonlocal msg_id
        for _ in range(count):
            msg_id += 1
            await ws.send_json({"id": msg_id, "type": "music_reactive/frame", "session_id": 1, "i": 1.0})
            await asyncio.sleep(0.05)

    # offline before the session even starts: nothing to capture yet
    hass.states.async_set(LIGHT, "unavailable")
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await frames(12)
    assert not on

    hass.states.async_set(LIGHT, "on", normal.attributes)
    await frames(30)
    assert on
    # drops out mid-session
    hass.states.async_set(LIGHT, "unavailable")
    await asyncio.sleep(0.05)
    sent = len(on)
    await frames(12)
    assert len(on) == sent
    # comes back: driving resumes, and the end still restores the original state
    hass.states.async_set(LIGHT, "on", normal.attributes)
    await frames(12)
    assert len(on) > sent
    await ws.send_json({"id": msg_id + 1, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await hass.async_block_till_done()
    assert on[-1].data["brightness"] == 100


async def test_music_colour_light_sets_static_colour(hass):
    # no mocked light services here: the real light services must reach our entity
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"]})
    entry = await _setup(hass)
    colour = "light.music_reactive_desk_music_colour"
    assert hass.states.get(colour).state == "off"  # default mode is scroll
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": colour, "hs_color": [240, 100], "brightness": 128}, blocking=True
    )
    await hass.async_block_till_done()
    assert entry.options["mode"] == "static"
    assert entry.options["color"] == [0, 0, 255]
    assert entry.options["max_brightness"] == 50
    state = hass.states.get(colour)
    assert state.attributes["hs_color"] == (240.0, 100.0)
    # off returns to the previous mode and leaves Follow music alone
    await hass.services.async_call("light", "turn_off", {"entity_id": colour}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["mode"] == "scroll"
    assert entry.options["enabled"] is True
    assert hass.states.get(colour).state == "off"
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.music_reactive_desk_colour_mode", "option": "frequency"},
        blocking=True,
    )
    await hass.services.async_call("light", "turn_on", {"entity_id": colour}, blocking=True)
    await hass.services.async_call("light", "turn_off", {"entity_id": colour}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["mode"] == "frequency"


GENERAL_SWITCH = "switch.music_reactive_general_settings_send_known_songs_early"


UNTITLED_SWITCH = "switch.music_reactive_general_settings_also_save_sound_without_a_title"


async def _general_menu(hass, choice: str):
    """Open the options of the general entry and pick one of the menu."""
    entry = session.general_entry(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": choice})


async def _wait_for(hass, condition, seconds: float = 1.0) -> float:
    """Wait until the condition holds. Returns how long that took."""
    loop = asyncio.get_running_loop()
    begin = loop.time()
    while not condition():
        assert loop.time() - begin < seconds
        await asyncio.sleep(0.005)
    return loop.time() - begin


async def test_general_settings_are_added_once_and_reach_the_client(hass, light, hass_ws_client):
    await _setup(hass)
    second = MockConfigEntry(domain=DOMAIN, data={"light": "light.b"}, unique_id="light.b", title="B")
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()
    general = [e for e in hass.config_entries.async_entries(DOMAIN) if e.unique_id == "general"]
    assert len(general) == 1
    assert hass.states.get(GENERAL_SWITCH).state == "on"

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    result = (await ws.receive_json())["result"]
    assert result["lights"] == [LIGHT, "light.b"]  # the general entry isn't a light
    assert (result["known_songs"], result["max_ahead"]) == (True, 0.5)

    await hass.services.async_call("switch", "turn_off", {"entity_id": GENERAL_SWITCH}, blocking=True)
    msg = await ws.receive_json()
    assert (msg["id"], msg["event"]) == (1, {"known_songs": False})
    assert hass.states.get(GENERAL_SWITCH).state == "off"
    await ws.send_json({"id": 2, "type": "music_reactive/start"})
    assert (await ws.receive_json())["event"] == {"ended": "replaced"}
    assert (await ws.receive_json())["result"]["known_songs"] is False

    # the same setting in the entry's options
    flow = await _general_menu(hass, "general")
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"known_songs": True, "save_untitled": True}
    )
    assert (await ws.receive_json())["event"] == {"known_songs": True}
    assert hass.states.get(GENERAL_SWITCH).state == "on"
    assert hass.states.get(UNTITLED_SWITCH).state == "on"

    assert await hass.config_entries.async_unload(general[0].entry_id)


async def test_an_early_frame_is_held_until_the_lights_delay(hass, light, hass_ws_client):
    on, _off = light
    entry = await _setup(hass, {"min_brightness": 0})
    number = "number.music_reactive_desk_light_delay"
    assert hass.states.get(number).state == "200"
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    frame = {"type": "music_reactive/frame", "session_id": 1, "i": 0.0}
    await ws.send_json({**frame, "id": 2, "l": 0.0})  # joins the session
    await _wait_for(hass, lambda: len(on) == 1)
    await asyncio.sleep(0.3)

    await ws.send_json({**frame, "id": 3, "l": 1.0, "a": 0.5})
    took = await _wait_for(hass, lambda: on[-1].data["brightness"] == 255)
    assert 0.25 < took < 0.45  # 0.5 s early, and the light needs 0.2 s

    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 450}, blocking=True)
    assert entry.options["delay"] == 450
    await asyncio.sleep(0.3)
    await ws.send_json({**frame, "id": 4, "l": 0.5, "a": 0.5})
    took = await _wait_for(hass, lambda: on[-1].data["brightness"] < 200)
    assert took < 0.2


async def test_an_early_frame_that_comes_after_a_later_one_is_dropped(hass, monkeypatch):
    entry = SimpleNamespace(entry_id="desk", options={"delay": 200})
    current = session.Session(hass, 1, "Desk", lambda reason: None, lambda event: None)
    calls, applied = [], []
    loop = SimpleNamespace(call_later=lambda wait, due: calls.append((wait, due)))
    with monkeypatch.context() as patch:
        patch.setattr(session, "time", SimpleNamespace(monotonic=lambda: 10.0))
        patch.setattr(current, "hass", SimpleNamespace(loop=loop))
        patch.setattr(current, "_apply", lambda entry, frame: applied.append(frame.intensity))
        current._hold(entry, Frame(0.2, 0, False), 0.5)
        current._hold(entry, Frame(0.1, 0, False), 0.4)
        assert [wait for wait, _ in calls] == pytest.approx([0.3, 0.2])
        for _, due in calls:  # the later one reaches the light first
            due()
        assert applied == [0.2]
    current.end("stop")


async def test_all_held_frames_are_dropped(hass, monkeypatch):
    entry = SimpleNamespace(entry_id="desk", options={"delay": 200})
    current = session.Session(hass, 1, "Desk", lambda reason: None, lambda event: None)
    waiting = []

    def call_later(wait, due):
        waiting.append(due)
        return Mock(cancel=lambda: waiting.remove(due))

    with monkeypatch.context() as patch:
        patch.setattr(session, "time", SimpleNamespace(monotonic=lambda: 10.0))
        patch.setattr(current, "hass", SimpleNamespace(loop=SimpleNamespace(call_later=call_later)))
        for _ in range(2):  # due at the very same moment
            current._hold(entry, Frame(0.2, 0, False), 0.5)
        assert len(waiting) == 2
        current._drop_held("desk")
        assert not waiting
    current.end("stop")


async def test_a_live_frame_drops_the_held_ones(hass, light, hass_ws_client):
    on, _off = light
    await _setup(hass, {"min_brightness": 0})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    frame = {"type": "music_reactive/frame", "session_id": 1, "i": 0.0}
    await ws.send_json({**frame, "id": 2, "l": 1.0, "a": 0.5})
    await ws.send_json({**frame, "id": 3, "l": 0.2})  # it turned out to be another song
    await _wait_for(hass, lambda: on)
    await asyncio.sleep(0.6)
    assert all(call.data["brightness"] < 60 for call in on)

    # the end of the session drops them too
    await ws.send_json({**frame, "id": 4, "l": 1.0, "a": 0.5})
    await ws.send_json({"id": 5, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await asyncio.sleep(0.6)
    assert all(call.data["brightness"] <= 100 for call in on)


async def test_each_light_gets_the_frame_at_its_own_time(hass, light, hass_ws_client):
    hass.states.async_set("light.b", "on", {"supported_color_modes": ["brightness"], "brightness": 100})
    times: dict[str, float] = {}

    async def turn_on(call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        times.setdefault(entity_id if isinstance(entity_id, str) else entity_id[0], hass.loop.time())

    hass.services.async_register("light", "turn_on", turn_on)
    await _setup(hass, {"delay": 400})
    second = MockConfigEntry(
        domain=DOMAIN,
        data={"light": "light.b"},
        options={**DEFAULT_OPTIONS, "delay": 0},
        unique_id="light.b",
        title="B",
    )
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    begin = hass.loop.time()
    await ws.send_json(
        {"id": 2, "type": "music_reactive/frame", "session_id": 1, "i": 1.0, "l": 1.0, "b": True, "a": 0.5}
    )
    await _wait_for(hass, lambda: len(times) == 2)
    assert 0.05 < times[LIGHT] - begin < 0.3
    assert 0.4 < times["light.b"] - begin < 0.7
    await _stop(hass, ws, 3)


CALIBRATE = "switch.music_reactive_desk_calibrate"


async def _switch(hass, state: str) -> None:
    await hass.services.async_call("switch", f"turn_{state}", {"entity_id": CALIBRATE}, blocking=True)


async def _calibrating(hass, ws) -> None:
    """Start a session and calibrate the first light. The session has id 1, the client's answer id 90."""
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    assert not turned_on.done()
    await ws.send_json({"id": 90, "type": "music_reactive/calibrate", "session_id": 1, "active": True})
    assert (await ws.receive_json())["success"]
    await turned_on


async def test_calibrating_needs_a_client_and_a_light_that_is_on(hass, light, hass_ws_client, monkeypatch):
    await _setup(hass)
    with pytest.raises(ServiceValidationError, match="Start mrl-client"):
        await _switch(hass, "on")

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["hs"]})
    with pytest.raises(ServiceValidationError, match="Turn the light on"):
        await _switch(hass, "on")
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"], "brightness": 100})

    # an older client doesn't answer
    monkeypatch.setattr(session, "CALIBRATION_ANSWER", 0.1)
    with pytest.raises(HomeAssistantError, match="didn't answer"):
        await _switch(hass, "on")
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    assert (await ws.receive_json())["event"] == {"calibrate": False}

    # a client that can't play the click says so
    monkeypatch.setattr(session, "CALIBRATION_ANSWER", 5)
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    await ws.send_json({"id": 2, "type": "music_reactive/calibrate", "session_id": 1, "active": False})
    assert (await ws.receive_json())["success"]
    with pytest.raises(HomeAssistantError, match="can't play the click"):
        await turned_on

    # it is switched off again before the client has answered
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    await _switch(hass, "off")
    assert (await ws.receive_json())["event"] == {"calibrate": False}
    with pytest.raises(HomeAssistantError):
        await turned_on

    # the session ends while the switch waits
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    await ws.send_json({"id": 3, "type": "music_reactive/stop", "session_id": 1})
    with pytest.raises(HomeAssistantError, match="can't play the click"):
        await turned_on
    assert (await ws.receive_json())["success"]


async def test_only_the_calibrated_light_flashes(hass, light, hass_ws_client):
    calls: dict[str, list] = {LIGHT: [], "light.b": []}

    async def turn_on(call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        entity_id = entity_id if isinstance(entity_id, str) else entity_id[0]
        calls[entity_id].append((hass.loop.time(), call.data.get("brightness")))
        attrs = dict(hass.states.get(entity_id).attributes)
        attrs["brightness"] = call.data.get("brightness", attrs.get("brightness"))
        hass.states.async_set(entity_id, "on", attrs)

    hass.services.async_register("light", "turn_on", turn_on)
    hass.states.async_set("light.b", "on", {"supported_color_modes": ["brightness"], "brightness": 77})
    # Follow music is off for the first light: it can still be calibrated.
    await _setup(hass, {"enabled": False, "delay": 300, "min_brightness": 60})
    second = MockConfigEntry(
        domain=DOMAIN, data={"light": "light.b"}, options=DEFAULT_OPTIONS, unique_id="light.b", title="B"
    )
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    ws = await hass_ws_client(hass)
    await _calibrating(hass, ws)
    frame = {"type": "music_reactive/frame", "session_id": 1}
    flash = {**frame, "c": True}
    await ws.send_json({**frame, "id": 91, "i": 0.7, "l": 0.7})  # music that was still on its way
    await ws.send_json({**flash, "id": 92, "i": 0.0, "l": 0.0, "a": 0.001})
    await _wait_for(hass, lambda: calls[LIGHT])
    assert calls[LIGHT][0][1] == 26  # darker than the light's own minimum, so that the flash shows
    await asyncio.sleep(0.3)

    begin = hass.loop.time()
    await ws.send_json({**flash, "id": 93, "i": 1.0, "l": 1.0, "a": 0.5})
    await _wait_for(hass, lambda: calls[LIGHT][-1][1] == 255)
    assert 0.15 < calls[LIGHT][-1][0] - begin < 0.35  # 0.5 s early, and the light needs 0.3 s
    assert not calls["light.b"]

    assert hass.states.get(CALIBRATE).state == "on"
    await _switch(hass, "off")
    assert hass.states.get(CALIBRATE).state == "off"
    assert (await ws.receive_json())["event"] == {"calibrate": False}
    await _wait_for(hass, lambda: calls[LIGHT][-1][1] == 100, 5)  # back to how it was
    count = len(calls[LIGHT])
    await ws.send_json({**flash, "id": 95, "i": 1.0, "l": 1.0, "a": 0.001})  # it had missed the end
    await asyncio.sleep(0.2)
    assert not calls["light.b"]
    await ws.send_json({**frame, "id": 96, "i": 1.0, "l": 1.0})
    await _wait_for(hass, lambda: calls["light.b"])  # and the music goes on with the other light
    assert len(calls[LIGHT]) == count
    await _stop(hass, ws, 97)


async def test_a_slow_light_still_goes_dark_after_a_flash(hass, light, hass_ws_client):
    levels = []

    async def turn_on(call: ServiceCall) -> None:
        levels.append(call.data.get("brightness"))
        await asyncio.sleep(0.6 if len(levels) == 1 else 0.02)  # busy during the first flash

    hass.services.async_register("light", "turn_on", turn_on)
    await _setup(hass)
    ws = await hass_ws_client(hass)
    await _calibrating(hass, ws)
    flash = {"type": "music_reactive/frame", "session_id": 1, "c": True, "a": 0.001}
    await ws.send_json({**flash, "id": 91, "i": 0.0, "l": 0.0})
    await _wait_for(hass, lambda: levels)
    for n in range(45):  # 0.5 s bright, then dark
        level = float(n < 10)
        await ws.send_json({**flash, "id": 92 + n, "i": level, "l": level})
        await asyncio.sleep(0.05)
    assert levels[1] > 100  # late, because the light was busy
    assert levels[-1] == 26
    await _stop(hass, ws, 200)


async def test_calibrating_ends_a_while_after_the_last_change(hass, light, hass_ws_client, monkeypatch):
    monkeypatch.setattr(session, "CALIBRATION_TIME", 1.0)
    entry = await _setup(hass)
    ws = await hass_ws_client(hass)
    await _calibrating(hass, ws)
    current = hass.data[DOMAIN]["session"]
    await asyncio.sleep(0.5)
    number = "number.music_reactive_desk_light_delay"
    begin = hass.loop.time()
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 250}, blocking=True)
    assert (await ws.receive_json())["event"] == {"calibrate": False}
    assert 0.95 < hass.loop.time() - begin < 1.9  # and not 1 s after the start
    assert current.calibrating is None
    assert hass.states.get(CALIBRATE).state == "off"
    assert entry.options["delay"] == 250

    # the client gives up, for example because the speaker is gone
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    answer = {"type": "music_reactive/calibrate", "session_id": 1}
    await ws.send_json({**answer, "id": 91, "active": True})
    assert (await ws.receive_json())["success"]
    await turned_on
    assert current.calibrating == entry.entry_id
    await ws.send_json({**answer, "id": 92, "active": False})
    assert (await ws.receive_json())["event"] == {"calibrate": False}
    assert (await ws.receive_json())["success"]
    assert current.calibrating is None
    await ws.send_json({**answer, "id": 93, "session_id": 7, "active": True})
    assert (await ws.receive_json())["error"]["code"] == "no_session"
    await _stop(hass, ws, 94)


async def test_removing_the_calibrated_light_lets_the_others_go_on(hass, light, hass_ws_client):
    entry = await _setup(hass)
    ws = await hass_ws_client(hass)
    await _calibrating(hass, ws)
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert (await ws.receive_json())["event"] == {"calibrate": False}
    assert hass.data[DOMAIN]["session"].calibrating is None
    await _stop(hass, ws, 91)


async def test_removing_a_light_that_waits_for_the_click(hass, light, hass_ws_client):
    entry = await _setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await ws.receive_json())["event"] == {"calibrate": True}
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await turned_on
    assert (await ws.receive_json())["event"] == {"calibrate": False}
    await ws.send_json({"id": 2, "type": "music_reactive/calibrate", "session_id": 1, "active": True})
    assert (await ws.receive_json())["success"]
    assert hass.data[DOMAIN]["session"].calibrating is None  # the answer came too late
    await _stop(hass, ws, 3)


class Computer:
    """A client that sends sound, faster than it would be heard."""

    def __init__(self, hass, ws, session_id: int) -> None:
        self.hass, self.ws, self.session = hass, ws, session_id
        self._id = session_id

    @classmethod
    async def connect(cls, hass, hass_ws_client, session_id: int = 1):
        ws = await hass_ws_client(hass)
        await ws.send_json({"id": session_id, "type": "music_reactive/start"})
        assert (await ws.receive_json())["success"]
        await hass.async_block_till_done()
        return cls(hass, ws, session_id)

    async def send(self, kind: str, **data) -> None:
        self._id += 1
        await self.ws.send_json(
            {"id": self._id, "type": f"music_reactive/{kind}", "session_id": self.session, **data}
        )

    async def play(self, blocks: np.ndarray, title: str = "", **frame) -> list[dict]:
        """Returns the events that Home Assistant sends meanwhile."""
        await self.send("playing", title=title, artist="Band" if title else "")
        for k in range(0, len(blocks), 128):
            sound = base64.b64encode(blocks[k : k + 128].tobytes()).decode()
            await self.send("frame", i=0.0, l=0.0, s=sound, **frame)
            await asyncio.sleep(0.04)  # no more than 30 a second
            await self.hass.async_block_till_done()
        return await self.events()

    async def events(self) -> list[dict]:
        self._id += 1
        await self.ws.send_json({"id": self._id, "type": "ping"})
        events = []
        while (msg := await self.ws.receive_json())["type"] != "pong":
            if msg["type"] == "event":
                events.append(msg["event"])
            else:
                assert msg["success"], msg
        return events

    async def stop(self) -> None:
        await self.send("stop")
        await self.events()
        await self.hass.async_block_till_done()


@pytest.fixture
def disk(hass, tmp_path, monkeypatch):
    """Where the songs of this test are saved."""
    monkeypatch.setattr(session, "SESSION_TIMEOUT", 60)  # a busy computer can take long over a frame
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    return tmp_path / ".cache" / DOMAIN


def _loud(seed: int, seconds: float = 40) -> np.ndarray:
    blocks = _song(seed, seconds)
    blocks["level"][:, 0] = 255
    return blocks


async def test_a_song_is_early_the_second_time(hass, light, hass_ws_client, disk):
    on, _off = light
    await _setup(hass, {"min_brightness": 0})
    song = _loud(1)
    computer = await Computer.connect(hass, hass_ws_client)
    assert await computer.play(song, "One") == []  # unknown: live, and that is dark here
    assert not disk.exists()  # nothing is written while it plays
    await computer.stop()
    assert len(list(disk.glob("*.song"))) == 1
    assert all(call.data["brightness"] < 10 for call in on[:-1])

    await asyncio.sleep(1)
    on.clear()
    computer = await Computer.connect(hass, hass_ws_client, 1000)
    assert await computer.play(song[:600], "One") == [{"early": True}]
    await _wait_for(hass, lambda: on and on[-1].data["brightness"] == 255)
    # another song: live again, without the frames that were held
    assert await computer.play(_loud(2, 8), "Two") == [{"early": False}]
    await _wait_for(hass, lambda: on[-1].data["brightness"] < 10)
    await computer.stop()
    assert len(list(disk.glob("*.song"))) == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the heartbeat of the client's connection
async def test_a_shutdown_saves_the_song_and_restores_the_light(
    hass, light, hass_ws_client, disk, monkeypatch
):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    on, _off = light
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    await computer.send("frame", i=1.0, l=1.0)
    await _wait_for(hass, lambda: on and on[-1].data["brightness"] == 255)
    await hass.async_stop(force=True)
    assert on[-1].data["brightness"] == 100
    assert len(list(disk.glob("*.song"))) == 1


@pytest.mark.parametrize("slow", ["light", "disk"])
async def test_a_shutdown_waits_for_the_light_and_the_disk(hass, hass_ws_client, disk, monkeypatch, slow):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    lamp = _LateLight(hass)
    await lamp.setup()
    await _setup(hass)

    def slowly(*args):
        time.sleep(0.5 if slow == "disk" else 0)
        return write_song(*args)

    monkeypatch.setattr("custom_components.music_reactive.store.write_song", slowly)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    assert lamp.brightness != 100
    lamp.slow = 0.3 if slow == "light" else 0
    await computer.send("stop")  # the client was closed just before
    await computer.events()
    await session.shut_down(hass)
    assert lamp.brightness == 100
    assert len(list(disk.glob("*.song"))) == 1
    await computer.ws.send_json({"id": 2000, "type": "music_reactive/start"})
    assert (await computer.ws.receive_json())["error"]["code"] == "stopping"


@pytest.mark.parametrize("lost", [0, 1, 2, 99])
async def test_a_shutdown_checks_that_the_light_is_back(hass, hass_ws_client, monkeypatch, lost):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.2)
    monkeypatch.setattr(drivers, "SHUTDOWN_CHECK", 1.0 if lost == 99 else 20)
    monkeypatch.setattr(drivers, "RESTORE_RETRIES", 99)
    seen, is_restored = [], drivers.GenericLightDriver.is_restored
    light, ws = await _started(hass, hass_ws_client)

    def look(driver):
        seen.append(is_restored(driver))
        if lost == 0 and len(seen) == 1:  # a music command lands after the restore was seen to work
            hass.loop.call_soon(light._arrives, {"brightness": 255})
        return seen[-1]

    monkeypatch.setattr(drivers.GenericLightDriver, "is_restored", look)
    await _play(hass, ws, 2, 4)
    await asyncio.sleep(0.3)  # no command is on its way
    assert light.brightness == 255
    light.lose = lost
    begin = time.monotonic()
    await session.shut_down(hass)
    took = time.monotonic() - begin
    if lost == 99:
        assert light.brightness == 255 and 1 <= took < 8 and not any(seen)
    else:
        assert light.brightness == 100
        assert seen == ([False] * lost if lost else [True, False]) + [True, True]


async def test_a_shutdown_checks_the_restore_of_the_session_before(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.1)
    light, ws = await _started(hass, hass_ws_client)
    await _play(hass, ws, 2, 4)
    light.lose, light.slow = 1, 0.5  # the restore is still on its way at the shutdown, and gets lost
    await ws.send_json({"id": 20, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await ws.send_json({"id": 21, "type": "music_reactive/start"})
    await ws.receive_json()
    await ws.send_json({"id": 22, "type": "music_reactive/frame", "session_id": 21, "i": 1.0})
    await _wait_for(
        hass, lambda: (now := hass.data[DOMAIN]["session"]) and now.session_id == 21 and now.drivers
    )
    await session.shut_down(hass)
    assert light.brightness == 100


@pytest.mark.parametrize("why", ["off", "going off", "offline", "never touched"])
async def test_a_shutdown_does_not_wait_without_need(hass, hass_ws_client, monkeypatch, why):
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 30)
    monkeypatch.setattr(drivers, "SHUTDOWN_CHECK", 30)
    light, ws = await _started(hass, hass_ws_client, on=why != "never touched")
    await _play(hass, ws, 2, 4)
    assert bool(light.commands) is (why != "never touched")
    if why in ("off", "going off"):
        off = {"entity_id": LIGHT} | ({"transition": 30} if why == "going off" else {})
        await hass.services.async_call("light", "turn_off", off, blocking=True)
        await asyncio.sleep(0.05)
        assert light.on is (why == "going off")
    elif why == "offline":
        light.lose = 9
        hass.states.async_set(LIGHT, "unavailable")
    async with asyncio.timeout(10):
        await session.shut_down(hass)
    if light.fade:
        light.fade.cancel()


async def test_nothing_is_saved_when_turned_off(hass, light, hass_ws_client, disk):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    # off and on again before the next frame: what was recorded is gone all the same
    for state in ("off", "on"):
        await hass.services.async_call(
            "switch", f"turn_{state}", {"entity_id": GENERAL_SWITCH}, blocking=True
        )
    assert await computer.events() == [{"known_songs": False}, {"known_songs": True}]
    await computer.stop()
    assert not disk.exists()


@pytest.mark.parametrize("wanted", [True, False])
async def test_sound_without_a_title(hass, light, hass_ws_client, disk, wanted):
    await _setup(hass)
    assert hass.states.get(UNTITLED_SWITCH).state == "off"
    computer = await Computer.connect(hass, hass_ws_client)
    if wanted:  # also when it is turned on while the sound goes on
        await hass.services.async_call("switch", "turn_on", {"entity_id": UNTITLED_SWITCH}, blocking=True)
    await computer.play(_loud(1, 35))
    await computer.stop()
    assert disk.exists() == wanted


async def test_the_click_is_not_saved(hass, light, hass_ws_client, disk):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    turned_on = hass.async_create_task(_switch(hass, "on"))
    assert (await computer.ws.receive_json())["event"] == {"calibrate": True}
    await computer.send("calibrate", active=True)
    await computer.events()
    await turned_on
    await computer.play(_loud(2, 35), "Two", c=True)  # our client sends no sound with its flashes
    await computer.stop()
    assert not disk.exists()


async def test_saved_songs_can_be_seen_and_deleted(hass, light, hass_ws_client, disk):
    await _setup(hass)
    flow = await _general_menu(hass, "songs")
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "no_songs")

    await hass.services.async_call("switch", "turn_on", {"entity_id": UNTITLED_SWITCH}, blocking=True)
    computer = await Computer.connect(hass, hass_ws_client)
    for seed, title in ((1, "One"), (2, "Two"), (3, "")):
        await computer.play(np.concatenate([_song(seed, 32), np.zeros(60, _song(0, 1).dtype)]), title)
        await asyncio.sleep(0.6)
    await computer.play(_song(4, 40), "one")  # another version, or the rest of it
    await computer.stop()
    assert len(list(disk.iterdir())) == 4

    flow = await _general_menu(hass, "songs")
    options = flow["data_schema"].schema["songs"].config["options"]
    names = [option["label"] for option in options]
    assert flow["description_placeholders"]["count"] == "3"
    assert names[:2] == ["One - Band (1:12)", "Two - Band (0:32)"]  # the first one in both versions
    assert names[2].startswith("20") and names[2].endswith("(0:32)")  # when it was played
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"songs": [options[0]["value"]]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get(UNTITLED_SWITCH).state == "on"  # the settings stay
    assert len(list(disk.iterdir())) == 2
    assert "One" not in [song.title for song in get_store(hass).library.songs.values()]

    flow = await _general_menu(hass, "clear")
    assert flow["description_placeholders"]["count"] == "2"
    await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert not list(disk.iterdir())
    assert not len(get_store(hass).library.index.keys)


async def _hear(hass, hass_ws_client, *titles: str) -> None:
    computer = await Computer.connect(hass, hass_ws_client)
    for seed, title in enumerate(titles):
        await computer.play(np.concatenate([_song(seed, 32), np.zeros(60, _song(0, 1).dtype)]), title)
        await asyncio.sleep(0.6)
    await computer.stop()


async def _export_link(hass, client, songs: list[str]) -> str:
    """Make a link as a browser does, because it is signed for the user who asks for it."""
    url = "/api/config/config_entries/options/flow"
    flow = await (await client.post(url, json={"handler": session.general_entry(hass).entry_id})).json()
    url = f"{url}/{flow['flow_id']}"
    flow = await (await client.post(url, json={"next_step_id": "export"})).json()
    options = flow["data_schema"][0]["selector"]["select"]["options"]
    chosen = [option["value"] for option in options if option["label"].split(" - ")[0] in songs]
    flow = await (await client.post(url, json={"songs": chosen})).json()
    assert flow["step_id"] == "download"
    assert (await (await client.post(url, json={})).json())["type"] == "create_entry"
    return flow["description_placeholders"]["link"].split('"')[1]


async def _import(hass, client, data: bytes) -> dict:
    upload = await client.post("/api/file_upload", data={"file": io.BytesIO(data)})
    flow = await _general_menu(hass, "import")
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"file": (await upload.json())["file_id"]}
    )
    if flow["type"] is not FlowResultType.SHOW_PROGRESS:
        return flow  # it was that quick
    await hass.async_block_till_done()
    return await hass.config_entries.options.async_configure(flow["flow_id"])


async def test_songs_can_be_exported_and_imported(
    hass, light, hass_ws_client, hass_client, hass_client_no_auth, disk, monkeypatch
):
    await _setup(hass)
    flow = await _general_menu(hass, "export")
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "no_songs")
    await _hear(hass, hass_ws_client, "One", "Two")
    files = sorted(path.read_bytes() for path in disk.iterdir())

    assert await async_setup_component(hass, "config", {})
    client, store = await hass_client(), get_store(hass)
    browser = await hass_client_no_auth()  # a link can't send the token along
    response = await browser.get(await _export_link(hass, client, []))
    assert response.status == 200 and response.content_type == "application/zip"
    assert response.headers["Content-Disposition"].startswith('attachment; filename="music-reactive-songs-')
    everything = await response.read()
    with zipfile.ZipFile(io.BytesIO(everything)) as file:
        assert sorted(file.read(name) for name in file.namelist()) == files
    link = await _export_link(hass, client, ["Two"])
    with zipfile.ZipFile(io.BytesIO(await (await browser.get(link)).read())) as file:
        (two,) = (file.read(name) for name in file.namelist())
    assert two == next(s.path for s in store.library.songs.values() if s.title == "Two").read_bytes()

    link = await _export_link(hass, client, [])
    await store.delete([slot for slot, song in store.library.songs.items() if song.title == "One"])
    with zipfile.ZipFile(io.BytesIO(await (await browser.get(link)).read())) as file:
        assert [file.read(name) for name in file.namelist()] == [two]  # the other one was deleted since

    with monkeypatch.context() as patch:
        patch.setattr("custom_components.music_reactive.store.LIMIT", store.library.blocks)
        flow = await _import(hass, client, everything)
    assert flow["description_placeholders"] == {"added": "0", "known": "1", "no_room": "1", "damaged": "0"}
    flow = await _import(hass, client, everything)
    assert flow["description_placeholders"] == {"added": "1", "known": "1", "no_room": "0", "damaged": "0"}
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert sorted(path.read_bytes() for path in disk.iterdir()) == files
    assert {song.title for song in store.library.songs.values()} == {"One", "Two"}
    computer = await Computer.connect(hass, hass_ws_client, 1000)
    assert await computer.play(_song(0, 32)[:600]) == [{"early": True}]  # by its sound alone
    await computer.stop()

    flow = await _import(hass, client, b"not a zip file")
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "not_an_export")
    assert len(list(disk.iterdir())) == 2


async def test_the_result_of_a_quick_import_is_shown_too(hass, light, hass_client, disk, monkeypatch):
    await _setup(hass)
    await async_setup_component(hass, "file_upload", {})

    async def at_once(self, get_file):
        return Imported([], known=3)

    monkeypatch.setattr("custom_components.music_reactive.store.Store.import_file", at_once)
    flow = await _import(hass, await hass_client(), b"")
    assert (flow["step_id"], flow["description_placeholders"]["known"]) == ("imported", "3")
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_an_import_goes_on_when_its_window_is_closed(hass, light, disk, tmp_path):
    await _setup(hass)
    store = get_store(hass)
    path = tmp_path / "songs.zip"
    export, song = Export(), write_song(tmp_path / "friend", Piece("One", "Band", _song(0, 32)))
    path.write_bytes(export.add(song) + export.close())
    started, go_on = threading.Event(), threading.Event()

    @contextlib.contextmanager
    def slowly():
        started.set()
        assert go_on.wait(5)
        yield path

    importing = hass.async_create_task(store.import_file(slowly))
    await hass.async_add_executor_job(started.wait, 5)
    importing.cancel()
    await asyncio.sleep(0)
    go_on.set()
    await hass.async_block_till_done()
    assert importing.cancelled()
    assert [song.title for song in store.library.songs.values()] == ["One"]
    assert [song.path for song in store.library.songs.values()] == list(disk.iterdir())


async def test_an_export_link_is_for_administrators_and_does_not_last(
    hass,
    light,
    hass_ws_client,
    hass_client,
    hass_client_no_auth,
    hass_read_only_access_token,
    disk,
    monkeypatch,
):
    await _setup(hass)
    await _hear(hass, hass_ws_client, "One")
    assert await async_setup_component(hass, "config", {})
    client, browser = await hass_client(), await hass_client_no_auth()
    old, link = await _export_link(hass, client, []), await _export_link(hass, client, [])
    assert (await browser.get(old)).status == 404  # only the last one counts
    path = link.split("?")[0]
    assert (await browser.get(path)).status == 401
    reader = {"Authorization": f"Bearer {hass_read_only_access_token}"}
    assert (await browser.get(path, headers=reader)).status == 403
    assert (await client.get(path[:-1])).status == 404
    assert (await browser.get(link)).status == 200
    monkeypatch.setattr("custom_components.music_reactive.http.VALID_FOR", timedelta(seconds=-1))
    assert (await browser.get(await _export_link(hass, client, []))).status == 401


async def test_a_completed_song_takes_the_place_of_its_parts(hass, light, hass_ws_client, disk, monkeypatch):
    await _setup(hass)
    await _hear(hass, hass_ws_client, "One", "Two")
    store = get_store(hass)
    library = store.library
    one, _ = sorted(library.songs, key=lambda slot: library.songs[slot].title)
    longer = Piece("One", "Band", _song(0, 42))
    monkeypatch.setattr("custom_components.music_reactive.store.LIMIT", longer.n + 100)
    new = library.new_slot()
    there = []  # the files while the new one is made sure to be on the disk
    monkeypatch.setattr(os, "fsync", lambda _: there.append({path.suffix for path in disk.iterdir()}))
    before = library.songs[one].path
    store._start_save(new, longer, [one])
    await hass.async_block_till_done()
    assert there == [{".song", ".part"}] and not before.exists()
    assert list(library.songs) == [new]  # "Two" had to make room
    assert list(disk.iterdir()) == [library.songs[new].path]

    # A list of songs that was opened before that
    store._offer = ("key", [one])
    assert store.export("key") == [library.songs[new]]
    await store.delete([one])
    assert not library.songs and not list(disk.iterdir())

    # Deleted while the rest of it is about to be saved
    new = library.new_slot()
    store._start_save(new, longer, [])
    await hass.async_block_till_done()
    assert list(library.songs) == [new]
    pending = library.new_slot()
    async with store._lock:
        deleting = hass.async_create_task(store.delete([new]))
        await asyncio.sleep(0)
        store._start_save(pending, longer, [new])
    await deleting
    await hass.async_block_till_done()
    assert not library.songs and not list(disk.iterdir())


async def test_a_deleted_song_is_live_at_once(hass, light, hass_ws_client, disk):
    await _setup(hass)
    song = _loud(1)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(np.concatenate([song, np.zeros(60, song.dtype)]), "One")
    await computer.play(song[:600], "One")
    await get_store(hass).delete()
    await computer.play(song[600:], "One")
    await computer.stop()
    assert not list(disk.iterdir())  # nor is the rest of it saved again


async def test_deleting_everything_includes_the_song_about_to_be_saved(hass, light, hass_ws_client, disk):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    store = get_store(hass)
    async with store._lock:  # the disk is busy
        deleting = hass.async_create_task(store.delete())
        await asyncio.sleep(0)
        hass.data[DOMAIN]["session"].end("stopped")
        await asyncio.sleep(0.05)
    await deleting
    await hass.async_block_till_done()
    assert not list(disk.glob("*"))
    assert not store.library.songs


async def test_a_song_that_cannot_be_deleted_is_reported(
    hass, light, hass_ws_client, disk, monkeypatch, caplog
):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    await computer.stop()

    def refuse(self, missing_ok=False):
        raise PermissionError("not allowed")

    monkeypatch.setattr("pathlib.Path.unlink", refuse)
    await get_store(hass).delete()
    assert "Could not delete a saved song" in caplog.text


async def test_the_songs_go_with_the_general_settings(hass, light, hass_ws_client, disk):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    await computer.stop()
    assert disk.exists()
    await hass.config_entries.async_remove(session.general_entry(hass).entry_id)
    await hass.async_block_till_done()
    assert not disk.exists()


async def test_a_song_that_cannot_be_read_is_forgotten(hass, light, hass_ws_client, disk):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    await computer.stop()
    next(disk.iterdir()).unlink()  # someone cleaned up the folder
    computer = await Computer.connect(hass, hass_ws_client, 1000)
    assert await computer.play(_loud(1, 35), "One") == []
    await computer.stop()
    assert len(list(disk.iterdir())) == len(get_store(hass).library.songs) == 1  # saved afresh


async def test_a_song_is_kept_if_the_disk_fails_for_a_moment(hass, light, hass_ws_client, disk, monkeypatch):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.play(_loud(1, 35), "One")
    await computer.stop()
    (song,) = disk.iterdir()

    def fail(path):
        raise OSError(24, "Too many open files")

    with monkeypatch.context() as patch:
        patch.setattr("custom_components.music_reactive.store.read_song", fail)
        computer = await Computer.connect(hass, hass_ws_client, 1000)
        assert await computer.play(_loud(1, 10), "One") == []
        await computer.stop()
    assert list(disk.iterdir()) == [song]
    computer = await Computer.connect(hass, hass_ws_client, 2000)
    assert await computer.play(_loud(1, 10), "One") == [{"early": True}]
    await computer.stop()


async def test_a_full_disk_is_reported_once(hass, light, hass_ws_client, disk, monkeypatch, caplog):
    monkeypatch.setattr("custom_components.music_reactive.songs.MIN_FREE", 1 << 62)
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    for seed in (1, 2):
        await computer.play(_loud(seed, 35), str(seed))
        await asyncio.sleep(0.4)
    await computer.stop()
    assert caplog.text.count("Songs are not being saved") == 1
    assert not list(disk.iterdir())


@pytest.mark.parametrize("sound", ["", "x", "AAAA", "A" * 4000, 5])
async def test_a_frame_with_damaged_sound_is_refused(hass, light, hass_ws_client, sound):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.send("frame", i=0.0, s=sound)
    assert (await computer.ws.receive_json())["error"]["code"] == "invalid_format"


async def test_a_frame_without_proper_numbers_is_refused(hass, light, hass_ws_client):
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    for field in ("i", "f", "l", "a", "t"):
        for value in ("NaN", "x", None, []):
            await computer.send("frame", **{"i": 0.0, field: value})
            assert (await computer.ws.receive_json())["error"]["code"] == "invalid_format", (field, value)


async def test_a_number_that_is_too_large_is_cut_off(hass, light, hass_ws_client):
    on, _off = light
    await _setup(hass)
    computer = await Computer.connect(hass, hass_ws_client)
    await computer.send("frame", i=7, l="inf", f=-3, a=100)  # half a second is the most
    await _wait_for(hass, lambda: on)
    assert on[0].data["brightness"] == 255
    await computer.stop()
