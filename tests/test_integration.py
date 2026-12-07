"""Config flow, options and the websocket session against a plain HA light."""

import asyncio

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.music_reactive.const import DEFAULT_OPTIONS, DOMAIN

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
