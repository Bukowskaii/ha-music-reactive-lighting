import asyncio
import base64
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest
import websockets
from mrl_client import cli, titles
from mrl_client.analyzer import Features
from mrl_client.capture import BLOCK, SAMPLE_RATE
from mrl_client.sound import BEAT, MOST, SOUND, Fingerprint, Listener


def _music(seconds: float, seed: int = 0) -> np.ndarray:
    """Made-up music: chords that change four times a second, and a bit of hiss."""
    rng = np.random.default_rng(seed)
    t = np.arange(SAMPLE_RATE // 4) / SAMPLE_RATE
    chords = []
    for _ in range(int(4 * seconds)):
        notes = 110 * 2 ** (rng.integers(0, 48, 4) / 12)
        chords.append(
            sum(np.sin(2 * np.pi * f * h * t) / h for f in notes for h in (1, 2, 3)) * np.exp(-4 * t)
        )
    sound = 0.05 * np.concatenate(chords)
    return (sound + 0.001 * rng.standard_normal(len(sound))).astype(np.float32)


def _words(sound: np.ndarray) -> np.ndarray:
    fingerprint = Fingerprint()
    return np.array([fingerprint.word(b) for b in sound[: len(sound) // BLOCK * BLOCK].reshape(-1, BLOCK)])


def _differ(a: np.ndarray, b: np.ndarray) -> float:
    return np.bitwise_count(a.astype(np.uint32) ^ b.astype(np.uint32)).mean() / 32


def test_the_same_music_has_the_same_fingerprint_at_any_volume():
    music = _music(5)
    words = _words(music)
    assert _differ(words, _words(0.1 * music)) < 0.02
    assert _differ(words, _words(_music(5, seed=1))) > 0.4


def test_it_still_fits_when_the_blocks_start_elsewhere():
    # the second time, the capture is never in step with the first
    music = _music(5)
    words, later = _words(music), _words(music[BLOCK // 2 :])
    assert _differ(words[4 : len(later)], later[4:]) < 0.25  # FIND_LIMIT in the integration


def _heard(listener: Listener, sound: np.ndarray) -> None:
    for block in sound[: len(sound) // BLOCK * BLOCK].reshape(-1, BLOCK):
        listener.heard(time.monotonic(), block, Features(intensity=0.2, freq=0.4, bass=1.0, beat=False))


def _blocks(frame: dict) -> np.ndarray:
    """As the integration reads them."""
    return np.frombuffer(base64.b64decode(frame["s"]), [("word", "<u4"), ("level", "u1", (4,))])


def test_a_frame_holds_the_blocks_since_the_last_one(monkeypatch):
    listener, music = Listener(), _music(1)
    _heard(listener, music)
    assert listener.take() == {}  # off
    listener.on = True
    for k, block in enumerate(music[: 3 * BLOCK].reshape(-1, BLOCK)):
        listener.heard(10 + k / 10, block, Features(intensity=0.2, freq=0.4, bass=1.0, beat=True))
    monkeypatch.setattr("mrl_client.sound.time", SimpleNamespace(monotonic=lambda: 10.325))
    frame = listener.take()
    blocks = _blocks(frame)
    assert blocks["word"].tolist() == _words(music[: 3 * BLOCK]).tolist()
    assert blocks["level"][0].tolist() == [255, 51, 102, BEAT | SOUND]
    assert frame["t"] == pytest.approx(0.125)  # since the newest one
    assert listener.take() == {}
    _heard(listener, np.zeros(BLOCK, np.float32))
    assert _blocks(listener.take())["level"][0, 3] == 0  # silent


def test_nothing_is_kept_from_before_it_was_turned_off():
    listener = Listener()
    listener.on = True
    music = _music(2)
    _heard(listener, music)
    words = _blocks(listener.take())["word"]  # sending stalled: the oldest are left out
    assert words.tolist() == _words(music)[-MOST:].tolist()
    _heard(listener, _music(0.5))
    listener.on = False
    listener.on = True
    assert listener.take() == {}
    _heard(listener, music[: 3 * BLOCK])
    assert _blocks(listener.take())["word"].tolist() == _words(music[: 3 * BLOCK]).tolist()


def _args(url: str = "", **kwargs) -> SimpleNamespace:
    args = {"url": url, "token": "t", "device": None, "silence": 0.003, "stop_after_silence": 0}
    return SimpleNamespace(**{**args, "dry": False, "live": False, "name": "test", "fps": 20, **kwargs})


@pytest.mark.parametrize(("known", "live"), [(True, False), (False, False), (True, True), (None, False)])
async def test_sound_and_titles_are_only_sent_if_wanted(known, live):
    got = []

    async def ha(ws):
        await ws.send(json.dumps({"type": "auth_required", "ha_version": "x"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok"}))
        async for raw in ws:
            msg = json.loads(raw)
            got.append(msg)
            if msg["type"] == "music_reactive/frame":
                continue
            result = {}
            if msg["type"] == "music_reactive/start":
                result = {"session_id": msg["id"], "lights": []}  # an old version says no more than this
                result |= {} if known is None else {"max_ahead": 0.5, "known_songs": known}
            await ws.send(json.dumps({"id": msg["id"], "type": "result", "success": True, "result": result}))

    async with websockets.serve(ha, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        runner = cli.Runner(_args(f"http://127.0.0.1:{port}", live=live))
        runner.capture.latest.features = Features(intensity=0.1, freq=0.1, bass=0.1, beat=False)
        runner.titles.latest = ("Song", "Band")
        assert await runner.ensure_connected()
        for _ in range(3):
            _heard(runner.listener, _music(0.25))
            await runner.tick()
            runner.update()
        await runner.stop()
        runner.update()
        await runner.conn.close()
    wanted = bool(known) and not live
    named = [(m["title"], m["artist"]) for m in got if m["type"] == "music_reactive/playing"]
    assert named == ([("Song", "Band")] if wanted else [])
    frames = [m for m in got if m["type"] == "music_reactive/frame"]
    assert len(frames) == 3
    assert ["s" in m for m in frames[1:]] == [wanted] * 2
    if wanted:  # the title comes after the sound from before it was known
        kinds = [m["type"].split("/")[1] for m in got if m["type"].startswith("music_reactive/")]
        assert kinds[:4] == ["start", "frame", "frame", "playing"]
    assert not runner.listener.on


async def test_every_change_of_the_switch_counts(monkeypatch):
    monkeypatch.setattr(cli.HAConnection, "closed", False)
    runner = cli.Runner(_args())
    runner.session = 1
    runner.conn = cli.HAConnection("", "", runner.update)
    seen = []

    async def news():  # both before the next frame
        for event in ({"known_songs": True}, {"early": True}, {"known_songs": False}, {"early": False}):
            yield json.dumps({"id": 1, "type": "event", "event": event})
            seen.append((runner.listener.on, runner.conn.early))

    runner.conn._iter = news
    await runner.conn._read()
    assert seen == [(True, False), (True, True), (False, True), (False, False)]


async def test_the_end_of_a_session_stops_listening_at_once(monkeypatch):
    monkeypatch.setattr(cli.HAConnection, "closed", False)
    runner = cli.Runner(_args())
    runner.session = 1
    runner.conn = cli.HAConnection("", "", runner.update)
    runner.conn.known_songs = True
    runner.update()
    assert runner.listener.on
    await runner.conn.ended.put((1, "timeout"))
    runner.check_ended()
    assert not runner.listener.on


@pytest.mark.parametrize("trouble", [OSError, AttributeError, None])
async def test_titles_are_only_read_while_wanted(monkeypatch, trouble):
    asked = []

    async def ask(self):
        asked.append(1)
        if len(asked) == 2:  # the player was closed just then
            if trouble is None:
                await asyncio.Event().wait()  # no answer at all
            raise trouble
        return "Song", "Band"

    monkeypatch.setattr(titles.Titles, "_ask", ask)
    reader, wanted = titles.Titles(), False
    reader.supported = True
    seen = []

    async def pause(seconds):
        nonlocal wanted
        seen.append((len(asked), reader.latest))
        wanted = len(seen) < 4
        reader.supported = len(seen) < 5  # which ends it

    monkeypatch.setattr(titles, "ANSWER", 0.2)
    monkeypatch.setattr(titles, "asyncio", SimpleNamespace(sleep=pause, timeout=asyncio.timeout))
    await reader.watch(lambda: wanted)
    song = ("Song", "Band")
    assert seen == [(0, titles.NOTHING), (1, song), (2, titles.NOTHING), (3, song), (3, titles.NOTHING)]


async def test_the_title_comes_from_the_player_that_plays(monkeypatch):
    def player(status, title):
        async def song():
            return SimpleNamespace(title=title, artist=None)

        info = SimpleNamespace(playback_status=status)
        return SimpleNamespace(get_playback_info=lambda: info, try_get_media_properties_async=song)

    async def request():
        return manager

    control = SimpleNamespace(
        GlobalSystemMediaTransportControlsSessionManager=SimpleNamespace(request_async=request),
        GlobalSystemMediaTransportControlsSessionPlaybackStatus=SimpleNamespace(PLAYING="playing"),
    )
    monkeypatch.setattr(titles, "importlib", SimpleNamespace(import_module=lambda name: control))
    reader = titles.Titles()
    reader.supported = True
    other = player("playing", "Other")
    for current, players, title in (
        (player("paused", "Current"), [other], "Other"),
        (player("playing", "Current"), [other], "Current"),
        (player("playing", ""), [other], "Other"),
        (None, [], ""),
    ):
        manager = SimpleNamespace(
            get_current_session=lambda current=current: current, get_sessions=lambda players=players: players
        )
        reader._manager = None
        assert await reader.now() == (title, "")


async def test_no_titles_where_they_cannot_be_read(monkeypatch):
    async def ask(self):
        raise ImportError

    monkeypatch.setattr(titles.Titles, "_ask", ask)
    reader = titles.Titles()
    reader.supported = True
    await asyncio.wait_for(reader.watch(lambda: True), 5)  # it gives up
    assert reader.latest == titles.NOTHING and not reader.supported
