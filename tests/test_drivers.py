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
    hass.states.async_set(LIGHT, "on")
    driver = FakeDriver(hass, rate=20)
    driver.start()
    yield driver
    await driver.stop()
    await driver._verify_task


async def test_an_update_shows_the_loudest_moment_or_the_average_when_updates_are_rare(hass):
    driver = FakeDriver(hass, rate=5)
    driver._sender = asyncio.current_task()  # as if it were sending: levels add up
    for gap, expected in ((0.2, 0.9), (0.5, 0.4)):
        for hue, level in ((10, 0.1), (20, 0.9), (30, 0.2)):
            driver.update(Colour(hue, 1, level))
        assert driver._take(gap) == Colour(30, 1, pytest.approx(expected))
        assert driver._take(gap) is None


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
    await _feed(driver, 0.3)
    before = len(driver.sent)
    await _feed(driver, 0.7)
    assert min(driver.gaps()[before:]) >= 0.19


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
