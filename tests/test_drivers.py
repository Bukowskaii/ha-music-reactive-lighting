"""Pacing: what each update carries, and backing off when a light struggles."""

import asyncio
from itertools import pairwise

import pytest

from custom_components.music_reactive import drivers
from custom_components.music_reactive.colour import Colour

LIGHT = "light.desk"


class FakeDriver(drivers.Driver):
    """Takes `delay` seconds per command, or fails."""

    delay = 0.0
    fail = False

    def __init__(self, hass, rate: float) -> None:
        super().__init__(hass, LIGHT, rate)
        self.sent: list[tuple[float, float]] = []
        self.in_flight = self.most_in_flight = 0

    def read_prior(self) -> None: ...

    def is_restored(self) -> bool:
        return True

    async def async_restore(self) -> None: ...

    async def async_send(self, colour: Colour) -> None:
        self.sent.append((asyncio.get_running_loop().time(), colour.brightness))
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            if self.fail:
                raise RuntimeError("no answer")
        finally:
            self.in_flight -= 1

    def gaps(self) -> list[float]:
        return [b - a for (a, _), (b, _) in pairwise(self.sent)]


async def _feed(driver: FakeDriver, seconds: float) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        driver.update(Colour(0, 1, 0.5))
        await asyncio.sleep(0.01)


@pytest.fixture
async def driver(hass, monkeypatch):
    monkeypatch.setattr(drivers, "SLOW_COMMAND", 0.05)
    monkeypatch.setattr(drivers, "MAX_INTERVAL", 0.4)
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.01)
    monkeypatch.setattr(drivers, "RESTORE_SETTLE", 0.05)
    monkeypatch.setattr(drivers, "REFRESH", 0)  # send every update, so that pacing shows
    hass.states.async_set(LIGHT, "on")
    driver = FakeDriver(hass, rate=20)
    driver.start()
    yield driver
    await driver.stop()
    await driver._verify_task


async def test_an_update_shows_the_loudest_moment_or_the_average_when_updates_are_rare(hass):
    hass.states.async_set(LIGHT, "on")
    driver = FakeDriver(hass, rate=5)
    driver._sender = asyncio.current_task()  # as if it were sending: levels add up
    for interval, expected in ((0.2, 0.9), (0.5, 0.4)):
        driver._cadence = interval
        for hue, level in ((10, 0.1), (20, 0.9), (30, 0.2)):
            driver.update(Colour(hue, 1, level))
        assert driver._take(interval) == Colour(30, 1, pytest.approx(expected))
        assert driver._take(interval) is None


@pytest.fixture
async def showing(hass):
    """A driver whose light shows half brightness."""
    hass.states.async_set(LIGHT, "on")
    driver = FakeDriver(hass, rate=5)
    driver._sender = asyncio.current_task()
    driver._shown = Colour(0, 1, 0.5)
    return driver


@pytest.mark.parametrize(
    ("levels", "swing", "expected"),
    [
        ((0.55, 0.45), 1.0, None),  # nobody would notice
        ((0.7, 0.5), 1.0, 0.7),  # a beat, even if it is over already
        ((0.55, 0.3), 1.0, 0.3),  # after a beat, down to where the music is now
        ((0.55, 0.5), 0.2, 0.55),  # a beat on a light that is only allowed small changes
        ((0.5, 0.5), 0.0, None),  # fixed brightness
    ],
)
async def test_only_changes_worth_seeing_are_sent(showing, levels, swing, expected):
    for level in levels:
        showing.update(Colour(0, 1, level, swing))
    sent = showing._take(0.2)
    assert (sent and sent.brightness) == expected


async def test_a_level_that_was_skipped_does_not_come_back_later(showing):
    showing.update(Colour(0, 1, 0.6))
    assert showing._take(0.2) is None
    showing.update(Colour(0, 1, 0.3))
    assert showing._take(0.2).brightness == 0.3


async def test_swells_on_a_slow_light_add_up_until_they_show(showing):
    showing._cadence = 0.5
    for level, expected in ((0.6, None), (0.7, None), (0.8, 0.7)):
        showing.update(Colour(0, 1, level))
        sent = showing._take(0.5)
        assert (sent and sent.brightness) == (expected and pytest.approx(expected))


async def test_a_light_with_slow_commands_follows_the_average(driver, monkeypatch):
    monkeypatch.setattr(drivers, "SLOW_COMMAND", 0.5)
    monkeypatch.setattr(drivers, "BEAT_GAP", 0.08)
    driver.delay = 0.1  # too slow for beats, but not struggling
    for n in range(80):
        driver.update(Colour(0, 1, 0.9 if n % 10 == 0 else 0.1))
        await asyncio.sleep(0.01)
    assert len(driver.sent) >= 5
    assert max(level for _, level in driver.sent[2:]) < 0.5


async def test_a_retry_after_a_rest_follows_the_average(driver, monkeypatch):
    monkeypatch.setattr(drivers, "BEAT_GAP", 0.12)
    driver.delay, driver.fail = 0.04, True  # answers in time, but then has to rest for 0.1 s
    driver.update(Colour(0, 1, 0.1))
    await asyncio.sleep(0.01)
    for level in (0.9, 0.1, 0.1, 0.1):
        driver.update(Colour(0, 1, level))
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.12)
    assert driver.sent[1][1] == pytest.approx(0.3)


async def test_an_unchanged_light_is_refreshed_now_and_then(hass, driver, monkeypatch):
    monkeypatch.setattr(drivers, "REFRESH", 0.2)
    loop = asyncio.get_running_loop()
    end = loop.time() + 1
    while loop.time() < end:
        driver.update(Colour(0, 1, 0.5))
        await asyncio.sleep(0.01)
    assert 4 <= len(driver.sent) <= 6  # 20 at the full rate


async def test_a_beat_after_a_quiet_moment_goes_out_at_once(driver, monkeypatch):
    monkeypatch.setattr(drivers, "REFRESH", 10.0)
    driver.rate = 2.9
    driver._interval = 1 / 2.9
    loop = asyncio.get_running_loop()
    for _ in range(50):
        driver.update(Colour(0, 1, 0.2))
        await asyncio.sleep(0.01)
    assert len(driver.sent) == 1
    beat = loop.time()
    driver.update(Colour(0, 1, 0.9))
    await asyncio.sleep(0.05)
    assert driver.sent[-1] == (pytest.approx(beat, abs=0.03), 0.9)


async def test_quick_beats_still_keep_to_the_rate(driver, monkeypatch):
    monkeypatch.setattr(drivers, "REFRESH", 1.0)
    for n in range(100):
        driver.update(Colour(0, 1, 0.2 + 0.7 * (n % 2)))
        await asyncio.sleep(0.01)
    assert len(driver.sent) >= 12
    assert min(driver.gaps()) >= 0.045


async def test_a_failed_update_is_sent_again(driver, monkeypatch):
    monkeypatch.setattr(drivers, "REFRESH", 1.0)
    driver.fail = True
    driver.update(Colour(0, 1, 0.5))
    await asyncio.sleep(0.05)
    driver.fail = False
    for _ in range(20):
        driver.update(Colour(0, 1, 0.5))
        await asyncio.sleep(0.01)
    assert len(driver.sent) == 2


@pytest.fixture
async def desk(hass):
    """A started driver for a colour light, and the calls it makes."""
    calls = []
    hass.services.async_register("light", "turn_on", lambda call: calls.append(dict(call.data)))
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"]})
    driver = drivers.GenericLightDriver(hass, LIGHT, 20)
    driver.start()
    yield driver, calls
    driver._restore = lambda: asyncio.sleep(0)
    await driver.stop()
    if driver._verify_task:
        driver._verify_task.cancel()


async def _hold(driver, seconds, level=0.5):
    end = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < end:
        driver.update(Colour(0, 1, level))
        await asyncio.sleep(0.01)


async def test_a_light_switched_off_and_on_gets_everything_again(hass, desk):
    driver, calls = desk
    await _hold(driver, 0.2)
    assert len(calls) == 1
    hass.states.async_set(LIGHT, "off", {"supported_color_modes": ["hs"]})
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"]})  # in its own white
    await hass.async_block_till_done()
    await _hold(driver, 0.2)
    assert len(calls) == 2
    assert {"brightness", "hs_color"} <= calls[1].keys()


async def test_a_quick_off_and_on_the_hub_never_reported_counts_too(hass, desk):
    driver, calls = desk
    hass.services.async_register("light", "turn_off", lambda call: None)
    await _hold(driver, 0.2)
    calls.clear()
    for service in ("turn_off", "turn_on"):
        await hass.services.async_call("light", service, {"entity_id": LIGHT}, blocking=True)
    assert calls.pop() == {"entity_id": [LIGHT]} or not calls
    await _hold(driver, 0.2)
    assert len(calls) == 1
    assert {"brightness", "hs_color"} <= calls[0].keys()


async def test_beats_do_not_put_off_the_colour_refresh(desk, monkeypatch):
    monkeypatch.setattr(drivers, "REFRESH", 0.4)
    driver, calls = desk
    await _hold(driver, 0.3)
    await _hold(driver, 0.25, 0.9)  # a beat just before the colour is due
    assert ["hs_color" in call for call in calls] == [True, False, True]


async def test_colour_is_left_out_while_it_barely_changes(hass, monkeypatch):
    calls = []
    hass.services.async_register("light", "turn_on", lambda call: calls.append(dict(call.data)))
    hass.states.async_set(LIGHT, "on", {"supported_color_modes": ["hs"]})
    driver = drivers.GenericLightDriver(hass, LIGHT, 5)
    driver.read_prior()
    await driver.async_prepare()

    async def send(hue, level):
        calls.clear()
        await driver.async_send(Colour(hue, 1, level))
        return "hs_color" in calls[0], calls[0]["brightness"]

    assert await send(0, 0.2) == (True, 51)
    assert await send(2, 1.0) == (False, 255)  # a beat
    assert await send(20, 0.2) == (True, 51)  # the hue moved
    assert await send(20, 1.0) == (False, 255)
    driver._drop_pending()  # it went off or offline, and may have lost the colour
    assert await send(20, 1.0) == (True, 255)
    monkeypatch.setattr(drivers, "REFRESH", 0.0)
    assert await send(20, 1.0) == (True, 255)


async def test_a_quick_light_gets_the_full_rate(driver):
    await _feed(driver, 0.6)
    assert 9 <= len(driver.sent) <= 13


@pytest.mark.parametrize("trouble", ["slow", "failing"])
async def test_a_struggling_light_gets_fewer_commands_and_recovers(driver, trouble):
    if trouble == "slow":
        driver.delay = 0.06
    else:
        driver.fail = True
    await _feed(driver, 2.0)
    assert driver.most_in_flight == 1
    assert len(driver.sent) <= 9  # 40 at the full rate
    assert driver.gaps()[-1] >= 0.4
    driver.delay, driver.fail = 0.0, False
    await _feed(driver, 3.5)
    assert driver.gaps()[-1] < 0.1


async def test_a_light_that_drops_out_gets_half_the_rate_afterwards(hass, driver):
    await _feed(driver, 0.3)
    hass.states.async_set(LIGHT, "unavailable")
    await _feed(driver, 0.1)
    before = len(driver.sent)
    await _feed(driver, 0.2)
    assert len(driver.sent) == before
    hass.states.async_set(LIGHT, "on")
    await _feed(driver, 1.0)
    assert min(driver.gaps()[before:]) >= 0.095  # 0.05 before
    assert 8 <= len(driver.sent) - before <= 12


async def test_a_short_dropout_between_two_updates_counts_too(hass, driver):
    await _feed(driver, 0.2)
    hass.states.async_set(LIGHT, "unavailable")
    hass.states.async_set(LIGHT, "on")
    await hass.async_block_till_done()
    before = len(driver.sent)
    await _feed(driver, 0.6)
    assert min(driver.gaps()[before:]) >= 0.095


async def test_a_changed_rate_applies_during_the_session(driver):
    await _feed(driver, 0.2)
    driver.rate = 5
    before = len(driver.sent)
    await _feed(driver, 1.0)
    assert min(driver.gaps()[before - 1 :]) >= 0.19  # from the last one at the old rate on


async def test_a_lowered_rate_also_holds_for_a_light_that_fails(driver):
    await _feed(driver, 0.2)
    driver.rate, driver.fail = 5, True
    before = len(driver.sent)
    await _feed(driver, 1.2)
    assert min(driver.gaps()[before - 1 :]) >= 0.19


async def test_a_rate_lowered_between_frames_holds_for_the_next_one(driver):
    await _feed(driver, 0.2)
    await asyncio.sleep(0.1)  # the wait at the old rate is over
    before = len(driver.sent)
    driver.rate = 5
    await _feed(driver, 0.3)
    assert driver.gaps()[before - 1] >= 0.19


@pytest.mark.parametrize("loud", ["before", "during"])
async def test_a_beat_around_a_short_dropout_is_not_shown_afterwards(hass, driver, loud):
    driver.rate = 5
    await _feed(driver, 0.5)
    before = len(driver.sent)
    while len(driver.sent) == before:  # until just after an update
        await _feed(driver, 0.01)
    if loud == "before":
        driver.update(Colour(0, 1, 1.0))
    hass.states.async_set(LIGHT, "unavailable")
    if loud == "during":
        driver.update(Colour(0, 1, 1.0))
    hass.states.async_set(LIGHT, "on")
    await _feed(driver, 0.6)
    assert [level for _, level in driver.sent[before + 1 :]] == [0.5] * (len(driver.sent) - before - 1)
    assert len(driver.sent) > before + 1


async def test_a_stuck_command_does_not_fill_the_memory(driver):
    driver.delay = 0.5
    await _feed(driver, 0.05)
    for _ in range(1000):
        driver.update(Colour(0, 1, 0.5))
    assert len(driver._levels) == drivers.MAX_LEVELS


async def test_what_an_offline_light_missed_is_not_shown_when_it_returns(hass, monkeypatch):
    monkeypatch.setattr(drivers, "ON_POLL", 0.05)
    monkeypatch.setattr(drivers, "ON_SETTLE", 0.05)
    monkeypatch.setattr(drivers, "RESTORE_SETTLE", 0.05)
    monkeypatch.setattr(drivers, "RESTORE_CHECK", 0.01)
    hass.states.async_set(LIGHT, "unavailable")
    driver = FakeDriver(hass, rate=20)
    driver.start()
    for level in (0.9, 1.0, 0.8, 0.1):
        driver.update(Colour(0, 1, level))
        await asyncio.sleep(0.02)
    assert len(driver._levels) == 1
    hass.states.async_set(LIGHT, "on")
    await asyncio.sleep(0.2)
    assert [level for _, level in driver.sent] == [0.1]
    await driver.stop()
    await driver._verify_task
