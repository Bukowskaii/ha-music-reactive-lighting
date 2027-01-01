"""mrl-client: make Home Assistant lights follow the music playing on this computer."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import sys
import time

import numpy as np

from . import __version__, config
from .analyzer import Features
from .capture import Capture, list_outputs
from .clicks import DRAIN, Clicks
from .ha import AuthError, CommandError, HAConnection
from .sound import Listener
from .titles import NOTHING, Titles

RETRY = 5.0
NOT_LOADED_RETRY = 10.0
CALIBRATION_FPS = 20  # at least, or a flash could fall between two frames
CHANGE_GAP = 0.1  # no other frame this shortly before a change, or it could overtake the change (s)


def _bar(x: float, width: int = 20) -> str:
    n = round(max(0.0, min(1.0, x)) * width)
    return "#" * n + "." * (width - n)


async def _login(url: str) -> int:
    token = getpass.getpass("Long-lived access token (HA profile > Security): ").strip()
    conn = HAConnection(url, token)
    try:
        await conn.connect()
    except AuthError as e:
        print(f"Authentication failed: {e}")
        return 1
    except OSError as e:
        print(f"Could not reach {url}: {e}")
        return 1
    await conn.close()
    where = config.save(url, token)
    print(f"Connected to Home Assistant {conn.ha_version}. Token saved in {where}.")
    return 0


class Runner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.listener = Listener()  # on while Home Assistant recognises songs
        self.titles = Titles()
        self.title = NOTHING  # as last sent
        self.clicks: Clicks | None = None  # while a light is being calibrated
        self.flash: bool | None = None  # what the last frame of a calibration said
        self.drained = 0.0  # when the last click of a calibration has gone by
        self.capture = Capture(args.device, args.silence, self.heard)
        self.conn: HAConnection | None = None
        self.session: int | None = None
        self.yielded = False  # another client took over; stay out of its way
        self.frames = 0
        self.max_ahead = 0.0  # how early Home Assistant takes frames (s); 0 = it doesn't
        self.told = False

    def heard(self, when: float, block: np.ndarray, features: Features) -> None:
        """Pass a captured block on (called by the capture thread)."""
        if (clicks := self.clicks) is not None:
            clicks.hear(when, block)
        else:
            self.listener.heard(when, block, features)

    def sounding(self) -> bool:
        return time.monotonic() - self.capture.latest.last_sound < 2.0

    def stopped_by_silence(self) -> bool:
        """Only with --stop-after-silence: has it been quiet long enough to hand the lights back?"""
        hold = self.args.stop_after_silence
        return hold > 0 and self.clicks is None and time.monotonic() - self.capture.latest.last_sound >= hold

    async def ensure_connected(self) -> bool:
        if self.conn is not None and not self.conn.closed:
            return True
        self.session = None
        self.update()
        try:
            self.conn = HAConnection(self.args.url, self.args.token, self.update)
            await self.conn.connect()
            print(f"Connected to Home Assistant {self.conn.ha_version}")
            return True
        except AuthError as e:
            raise SystemExit(f"Authentication failed ({e}); run `mrl-client login` again") from e
        except OSError as e:
            print(f"Cannot reach Home Assistant ({e}); retrying in {RETRY:.0f} s")
            self.conn = None
            await asyncio.sleep(RETRY)
            return False

    async def start(self) -> None:
        result = await self.conn.call("music_reactive/start", client_name=self.args.name)
        self.session = result["session_id"]
        self.max_ahead = result.get("max_ahead", 0.0)
        self.title = NOTHING
        lights = ", ".join(result["lights"]) or "none (enrol lights in the integration)"
        print(f"Session started: driving {lights}")

    async def stop(self) -> None:
        self.update_clicks(False)
        if self.session is not None and self.conn is not None and not self.conn.closed:
            with contextlib.suppress(CommandError, ConnectionError, TimeoutError, OSError):
                await self.conn.call("music_reactive/stop", session_id=self.session)
        if self.session is not None:
            print("Session ended: lights restored")
        self.session = None

    def check_ended(self) -> None:
        while self.conn is not None and not self.conn.ended.empty():
            sid, reason = self.conn.ended.get_nowait()
            if self.session is not None and sid in (self.session, -1):
                print(f"Session ended by Home Assistant ({reason})")
                self.session = None
                self.update()
                if reason == "replaced":
                    print("Another client took over; restart this one to take the lights back")
                    self.yielded = True

    async def tick(self) -> None:
        self.check_ended()
        if self.stopped_by_silence():
            self.yielded = False
            if self.session is not None:
                await self.stop()
            return
        if self.yielded:
            return
        if self.session is None:
            await self.start()
        if self.clicks is not None and await self.calibrate(self.clicks):
            return
        features, beat = self.capture.latest.take()
        if features is None:
            return
        await self.conn.send(
            "music_reactive/frame",
            session_id=self.session,
            i=round(features.intensity, 3),
            f=round(features.freq, 3),
            l=round(features.bass, 3),
            b=beat,
            **self.listener.take(),
        )
        self.frames += 1
        await self.send_title()  # after the sound that came before it

    async def send_title(self) -> None:
        """Tell Home Assistant when another song starts, if it saves songs."""
        title = self.titles.latest
        if self.listener.on and title != self.title:
            self.title = title
            await self.conn.call(
                "music_reactive/playing", session_id=self.session, title=title[0], artist=title[1]
            )

    async def calibrate(self, clicks: Clicks) -> bool:
        """Send a flash with every click. Returns False while the lights should still follow the music."""
        if clicks.error:
            print(clicks.error)
            self.conn.calibrate = False
            self.update()
            await self.conn.call("music_reactive/calibrate", session_id=self.session, active=False)
            return False
        if not clicks.known:
            return False
        if self.flash is None:
            await self.conn.call("music_reactive/calibrate", session_id=self.session, active=True)
            if self.clicks is not clicks:
                return False  # stopped in the meantime
        # A hit in a song waits half a frame for its turn on average, so the click does too.
        wait = 0.5 / self.args.fps
        now = time.monotonic()
        moment = now + self.max_ahead - wait
        bright, since, until = clicks.flash(moment)
        # The frame with a change says exactly when it comes. The frames in between repeat the level: a light
        # that was busy gets the brightest it missed, and would stay bright without another frame.
        changes = bright != self.flash
        if changes or until - moment > CHANGE_GAP:
            self.flash = bright
            ahead = (since if changes else moment) + wait - now
            ahead = max(0.001, min(ahead, self.max_ahead))  # 0 would mean live
            level = float(bright)
            await self.conn.send(
                "music_reactive/frame",
                session_id=self.session,
                i=level,
                l=level,
                f=0.5,
                a=round(ahead, 3),
                c=True,
            )
            self.frames += 1
        return True

    def update(self) -> None:
        """Do what Home Assistant last asked for, and nothing outside a session."""
        in_session = self.session is not None and self.conn is not None and not self.conn.closed
        self.update_clicks(in_session and self.max_ahead > 0 and self.conn.calibrate)
        clicking = self.clicks is not None or time.monotonic() < self.drained  # a click is not a song
        self.listener.on = in_session and self.conn.known_songs and not clicking and not self.args.live
        if self.listener.on and not self.told:
            self.told = True
            print(
                "Home Assistant saves the levels of songs (no audio) to be early the next time they play. "
                "To turn this off, use the switch in its General settings, or start the client with --live"
            )

    def update_clicks(self, wanted: bool) -> None:
        if wanted and self.clicks is None:
            print("Calibrating: move the light's delay in Home Assistant until it flashes with the click")
            self.flash = None
            self.clicks = Clicks(self.capture.latest.device or self.args.device)
            self.clicks.start()
        elif not wanted and self.clicks is not None:
            print("Calibration ended")
            self.clicks.stop()
            self.clicks = None
            self.drained = time.monotonic() + DRAIN

    def status(self) -> None:
        latest = self.capture.latest
        if latest.error:
            print(latest.error)
            return
        f = latest.features
        if f is None:
            return
        if self.session is None:
            state = "waiting for sound" if self.stopped_by_silence() else "idle"
        else:
            state = "sending" if self.sounding() else "sending (quiet)"
            if self.conn is not None and self.conn.early:
                state = "sending, early (known song)"
            if self.clicks is not None:
                state = "calibrating"
        print(
            f"[{_bar(f.intensity)}] whole {f.intensity:.2f}  [{_bar(f.bass)}] bass {f.bass:.2f}  "
            f"freq {f.freq:.2f}  "
            f"{state}  {self.frames} frames/s",
            flush=True,
        )
        self.frames = 0

    async def run(self) -> int:
        self.capture.start()
        titles = asyncio.create_task(self.titles.watch(lambda: self.listener.on))
        await asyncio.sleep(0.5)
        next_status = time.monotonic() + 1
        next_tick = time.monotonic()
        print(f"Listening to: {self.capture.latest.device or 'default output'}")
        try:
            while True:
                if self.capture.latest.error and not self.capture.is_alive():
                    print(self.capture.latest.error)
                    return 1
                if not self.args.dry:
                    if not await self.ensure_connected():
                        continue
                    try:
                        await self.tick()
                        self.update()
                    except CommandError as e:
                        if "unknown_command" in str(e):
                            print(
                                "Home Assistant doesn't know the music_reactive commands yet: it is "
                                "still starting, or the integration isn't installed. "
                                f"Retrying in {NOT_LOADED_RETRY:.0f} s"
                            )
                            self.session = None
                            self.update()
                            await asyncio.sleep(NOT_LOADED_RETRY)
                            continue
                        print(f"Home Assistant error: {e}")
                        self.session = None
                        self.update()
                        await asyncio.sleep(1)
                    except (ConnectionError, TimeoutError, OSError) as e:
                        print(f"Home Assistant error: {e}")
                        self.session = None
                        self.update()
                        if self.conn is not None:
                            await self.conn.close()
                        await asyncio.sleep(1)
                else:
                    self.capture.latest.take()
                    self.frames += 1
                if self.args.verbose and time.monotonic() >= next_status:
                    self.status()
                    next_status += 1
                fps = self.args.fps if self.clicks is None else max(self.args.fps, CALIBRATION_FPS)
                next_tick = max(next_tick + 1.0 / fps, time.monotonic())
                await asyncio.sleep(next_tick - time.monotonic())
        finally:
            self.capture.stop_event.set()
            titles.cancel()
            self.check_ended()
            self.update()
            await self.stop()
            if self.conn is not None:
                await self.conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mrl-client", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("login", help="save the Home Assistant URL and a long-lived access token")
    p.add_argument("url", help="e.g. http://homeassistant.local:8123")

    sub.add_parser("devices", help="list output devices that can be captured")

    p = sub.add_parser("run", help="capture audio and drive the enrolled lights")
    p.add_argument("--device", help="output device to listen to (part of its name); default: system default")
    p.add_argument("--fps", type=float, default=20, help="frames per second sent to HA (default 20)")
    p.add_argument("--silence", type=float, default=0.003, help="RMS below which audio counts as silence")
    p.add_argument(
        "--stop-after-silence",
        type=float,
        default=0,
        metavar="SECONDS",
        help="hand the lights back after this long without sound (default 0: keep them until "
        "the client stops or Follow music is turned off in HA)",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="don't send what Home Assistant needs to recognise songs (fingerprints and titles); the "
        "lights then always follow live",
    )
    p.add_argument("--name", default="mrl-client", help="client name shown in HA logs")
    p.add_argument("--dry", action="store_true", help="analyse only; do not connect to Home Assistant")
    p.add_argument("-v", "--verbose", action="store_true", help="print a level meter once a second")

    args = ap.parse_args(argv)
    if args.cmd == "login":
        return asyncio.run(_login(args.url))
    if args.cmd == "devices":
        for name in list_outputs():
            print(name)
        return 0

    args.fps = max(1.0, min(args.fps, 30.0))
    if args.dry:
        args.verbose = True
    else:
        args.url = config.get_url()
        if not args.url:
            print("No Home Assistant URL; run `mrl-client login URL` first (or set HA_URL)")
            return 2
        args.token = config.get_token(args.url)
        if not args.token:
            print("No access token; run `mrl-client login URL` first (or set HA_TOKEN)")
            return 2
    try:
        return asyncio.run(Runner(args).run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
