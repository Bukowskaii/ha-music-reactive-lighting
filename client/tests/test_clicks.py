import json
import time
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
import websockets
from mrl_client import cli, clicks
from mrl_client.analyzer import Features
from mrl_client.clicks import BLOCK, CLICK, FLASH, LOST, PERIOD, SAMPLE_RATE, Clicks

HALF_BLOCK = BLOCK / 2 / SAMPLE_RATE


def _track(seconds: float, stretch: float = 0.0, seed: int = 0) -> tuple[np.ndarray, list[float]]:
    """The click as the sound system plays it, up to `stretch` s late every time, and when the clicks are."""
    rng = np.random.default_rng(seed)
    sound = np.zeros(int(seconds * SAMPLE_RATE), np.float32)
    at, moments = 0.3, []
    while at + 0.1 < seconds:
        start = round(at * SAMPLE_RATE)
        sound[start : start + len(CLICK)] = CLICK
        moments.append(start / SAMPLE_RATE)
        at += PERIOD + rng.uniform(0, stretch)
    return sound, moments


def _hear(click: Clicks, sound: np.ndarray, begin: float = 100.0, jitter: float = 0.0):
    """Feed sound that starts at `begin`, with blocks up to `jitter` s late. Yields the time after each."""
    rng = np.random.default_rng(1)
    for k in range(0, len(sound) - BLOCK + 1, BLOCK):
        now = begin + (k + BLOCK) / SAMPLE_RATE
        click.hear(now + rng.uniform(0, jitter), sound[k : k + BLOCK])
        yield now


def _music(seconds: float) -> np.ndarray:
    """Chords with a sharp attack twice a second, near the pitch of the click, and a bit of hiss."""
    rng = np.random.default_rng(3)
    t = np.arange(SAMPLE_RATE // 2) / SAMPLE_RATE
    hits = []
    for _ in range(int(seconds * 2)):
        f = rng.uniform(200, 1500, 4)[:, None]
        chord = 0.1 * np.sum(np.sin(2 * np.pi * f * t), 0) * np.exp(-6 * t)
        hits.append(chord + 0.01 * rng.normal(size=t.size))
    return np.concatenate(hits).astype(np.float32)


@pytest.mark.parametrize(
    ("volume", "noise", "stretch", "jitter", "within"),
    [
        (1.0, 0.0, 0.0, 0.0, 0.001),
        (0.01, 0.0, 0.0, 0.0, 0.001),  # turned down
        (1.0, 0.03, 0.0, 0.0, 0.001),
        (1.0, 0.0, 0.01, 0.015, 0.02),  # what Windows does
    ],
)
def test_the_next_click_is_predicted(volume, noise, stretch, jitter, within):
    click = Clicks(None)
    sound, moments = _track(20, stretch)
    sound = volume * sound + noise * np.random.default_rng(2).standard_normal(len(sound)).astype(np.float32)
    begin, errors = 100.0, []
    due = [begin + m + HALF_BLOCK for m in moments]
    for now in _hear(click, sound, begin, jitter):
        if not click.known:
            assert now < due[0] + 0.05
            continue
        ahead = now + 0.45  # what the client asks for on every frame
        bright, since, _until = click.flash(ahead)
        last = max(m for m in due if m <= ahead + 0.03)
        if now > due[3]:
            errors.append(since - (last if bright else last + FLASH))
    errors = [e for e in errors if abs(e) < 0.5]  # just around a click the two can differ by one
    assert len(errors) > 200
    assert max(map(abs, errors)) <= within


def test_music_is_not_taken_for_the_click():
    click = Clicks(None)
    for _ in _hear(click, _music(20)):
        assert not click.known


def test_the_click_is_found_again_after_the_sound_stalled():
    click = Clicks(None)
    sound, moments = _track(8)
    for _ in _hear(click, sound):
        pass
    begin = 108.6  # the clicks go on, but not in step with the earlier ones
    for _ in _hear(click, sound, begin):
        pass
    _, since, until = click.flash(begin + moments[-1] + 0.1)
    assert until - since == FLASH
    assert since == pytest.approx(begin + moments[-1] + HALF_BLOCK, abs=0.002)


def test_it_gives_up_when_the_click_is_not_heard(monkeypatch):
    click = Clicks(None)
    assert not click.error
    now = time.monotonic()
    monkeypatch.setattr(clicks.time, "monotonic", lambda: now + LOST + 1)
    assert "isn't in the captured sound" in click.error


class _Speaker:
    """Plays nothing, but takes as long as a real one."""

    def __init__(self, fails: bool = False) -> None:
        self.fails = fails
        self.played = 0
        self.repeated = Event()

    def player(self, **kwargs):
        if self.fails:
            raise RuntimeError("no such device")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def play(self, sound):
        self.played += 1
        if self.played == 2:
            self.repeated.set()
        time.sleep(0.05)


def test_the_click_stops(monkeypatch):
    speaker = _Speaker()
    monkeypatch.setattr(clicks, "output", lambda device: speaker)
    click = Clicks("Desk")
    click.start()
    try:
        assert speaker.repeated.wait(5)
    finally:
        click.stop()
        click.join(5)
    assert not click.is_alive()
    assert not click.error


@pytest.mark.parametrize("fails", [False, True])
async def test_runner_flashes_with_the_click_while_home_assistant_wants_it(monkeypatch, fails):
    got, sockets = [], []

    async def ha(ws):
        sockets.append(ws)
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok"}))
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] != "music_reactive/frame":
                result = None
                if msg["type"] == "music_reactive/start":
                    result = {"session_id": msg["id"], "lights": [], "max_ahead": 0.5, "known_songs": True}
                await ws.send(
                    json.dumps({"id": msg["id"], "type": "result", "success": True, "result": result})
                )
            got.append({**msg, "at": time.monotonic()})

    async def tell(wanted: bool) -> None:
        await sockets[0].send(json.dumps({"id": 1, "type": "event", "event": {"calibrate": wanted}}))
        await cli.asyncio.sleep(0.05)

    async def ticks(seconds: float) -> list[dict]:
        await cli.asyncio.sleep(0.05)  # what was sent before has arrived by then
        got.clear()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            runner.capture.latest.features = live
            await runner.tick()
            runner.update()
            await cli.asyncio.sleep(0.02)
        return list(got)

    monkeypatch.setattr(clicks, "output", lambda device: _Speaker(fails))
    monkeypatch.setattr(cli, "DRAIN", 0.3)
    live = Features(intensity=0.1, freq=0.1, bass=0.1, beat=False)
    async with await websockets.serve(ha, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        args = SimpleNamespace(url=url, token="t", device=None, silence=0.003)
        args.stop_after_silence, args.dry, args.live, args.name, args.fps = 0, False, False, "test", 20
        runner = cli.Runner(args)
        assert await runner.ensure_connected()
        await ticks(0.1)
        assert runner.listener.on

        await tell(True)
        assert runner.clicks is not None
        assert not runner.listener.on  # the click isn't a song
        sent = await ticks(0.15)
        frames = [m for m in sent if m["type"] == "music_reactive/frame"]
        assert frames and all(m["i"] == 0.1 for m in frames)  # still the music
        answers = [m["active"] for m in sent if m["type"] == "music_reactive/calibrate"]
        if fails:
            assert answers == [False]
            assert runner.clicks is None
            await runner.conn.close()
            return
        assert answers == []

        begin = time.monotonic() - 0.5
        sound, moments = _track(0.5)
        for _ in _hear(runner.clicks, sound, begin):
            pass
        sent = await ticks(2.6)
        assert [m["type"] for m in sent[:2]] == ["music_reactive/calibrate", "music_reactive/frame"]
        assert sent[0]["active"] is True
        assert all(0 < m["a"] <= 0.5 and m["c"] for m in sent[1:])
        assert len(sent) > 30  # the level is repeated, for a light that was busy
        levels = [m["l"] for m in sent[1:]]
        flashes = [
            m["at"] + m["a"] for m, last in zip(sent[2:], levels, strict=False) if m["l"] == 1 and last == 0
        ]
        click = begin + moments[0] + HALF_BLOCK + 0.5 / args.fps  # as late as a hit in a song
        off = (flashes[-1] - click) % PERIOD
        assert min(off, PERIOD - off) < 0.03

        args.stop_after_silence = 0.1  # the pause between two clicks doesn't end the session
        assert "music_reactive/frame" in [m["type"] for m in await ticks(0.3)]
        assert runner.session is not None
        args.stop_after_silence = 0

        await tell(False)
        assert runner.clicks is None
        assert not runner.listener.on  # the last click may still be on its way
        sent = await ticks(0.4)
        assert runner.listener.on
        assert sent and all(m["i"] == 0.1 and "a" not in m for m in sent)
        await runner.conn.close()
