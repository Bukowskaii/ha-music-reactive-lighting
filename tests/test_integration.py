"""Config flow, options and the websocket session against a plain HA light."""

import asyncio

import pytest
from homeassistant import config_entries
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.music_reactive import drivers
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
    next `lose` of them get lost. A new command ends a running fade.
    """

    def __init__(self, hass: HomeAssistant, on: bool = True, delay: float = 0.0) -> None:
        self.hass, self.on, self.brightness, self.delay = hass, on, 100, delay
        self.ignore_off = False
        self.slow = 0.0
        self.lose = 0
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
        if not self.ignore_off:
            self.fade = self.hass.loop.call_later(call.data.get("transition", 0), self._off)

    def _off(self) -> None:
        self.on = False
        self._changed()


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
    await asyncio.sleep(0.1)
    assert light.brightness == 255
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
    await asyncio.sleep(0.1)
    assert light.brightness == 255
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
    monkeypatch.setattr(drivers, "ON_SETTLE", 0.3)
    monkeypatch.setattr(drivers, "OFF_SETTLE", 0.2)
    light, ws = await _started(hass, hass_ws_client, on=False)
    await _play(hass, ws, 2, 2)
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    await _play(hass, ws, 10, 4)
    fade = {"entity_id": LIGHT, "transition": 1}
    await hass.services.async_call("light", "turn_off", fade, blocking=True)
    session = 1
    if restart:
        await _stop(hass, ws, 19)
        session = 20
        await ws.send_json({"id": 20, "type": "music_reactive/start"})
        await ws.receive_json()
    for n in range(21, 47):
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
