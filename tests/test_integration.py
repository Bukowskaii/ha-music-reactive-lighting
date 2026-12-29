"""Config flow, options and the websocket session against a plain HA light."""

import asyncio

import pytest
from homeassistant import config_entries
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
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


async def test_effect_is_ended_again_if_the_light_missed_it(hass, hass_ws_client, monkeypatch):
    monkeypatch.setattr(drivers, "EFFECT_RETRY", 0.2)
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


async def test_effect_of_a_light_that_was_off_ends_for_the_music(hass, hass_ws_client):
    light = _EffectLight(hass, "Scene", on=False)
    await light.setup()
    await _setup(hass, {"max_rate": 10})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "music_reactive/start"})
    await ws.receive_json()
    await _play(hass, ws, 2, 12)
    assert light.on and light.mode == "hs"
    await ws.send_json({"id": 50, "type": "music_reactive/stop", "session_id": 1})
    await ws.receive_json()
    await hass.async_block_till_done()
    assert not light.on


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
            assert not off
            hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["hs"]})  # the user
    assert off


async def test_nothing_is_sent_while_the_light_is_unavailable(hass, light, hass_ws_client):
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
