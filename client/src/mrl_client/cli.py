"""mrl-client: make Home Assistant lights follow the music playing on this computer."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import sys
import time

from . import __version__, config
from .capture import Capture, list_outputs
from .ha import AuthError, CommandError, HAConnection

RETRY = 5.0
NOT_LOADED_RETRY = 10.0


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
        self.capture = Capture(args.device, args.silence)
        self.conn: HAConnection | None = None
        self.session: int | None = None
        self.yielded = False  # another client took over; stay out of its way
        self.frames = 0

    def sounding(self) -> bool:
        return time.monotonic() - self.capture.latest.last_sound < 2.0

    def stopped_by_silence(self) -> bool:
        """Only with --stop-after-silence: has it been quiet long enough to hand the lights back?"""
        hold = self.args.stop_after_silence
        return hold > 0 and time.monotonic() - self.capture.latest.last_sound >= hold

    async def ensure_connected(self) -> bool:
        if self.conn is not None and not self.conn.closed:
            return True
        self.session = None
        try:
            self.conn = HAConnection(self.args.url, self.args.token)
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
        lights = ", ".join(result["lights"]) or "none (enrol lights in the integration)"
        print(f"Session started: driving {lights}")

    async def stop(self) -> None:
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
        )
        self.frames += 1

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
        print(
            f"[{_bar(f.intensity)}] whole {f.intensity:.2f}  [{_bar(f.bass)}] bass {f.bass:.2f}  "
            f"freq {f.freq:.2f}  "
            f"{state}  {self.frames} frames/s",
            flush=True,
        )
        self.frames = 0

    async def run(self) -> int:
        self.capture.start()
        period = 1.0 / self.args.fps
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
                    except CommandError as e:
                        if "unknown_command" in str(e):
                            print(
                                "Home Assistant doesn't know the music_reactive commands yet: it is "
                                "still starting, or the integration isn't installed. "
                                f"Retrying in {NOT_LOADED_RETRY:.0f} s"
                            )
                            self.session = None
                            await asyncio.sleep(NOT_LOADED_RETRY)
                            continue
                        print(f"Home Assistant error: {e}")
                        self.session = None
                        await asyncio.sleep(1)
                    except (ConnectionError, TimeoutError, OSError) as e:
                        print(f"Home Assistant error: {e}")
                        self.session = None
                        if self.conn is not None:
                            await self.conn.close()
                        await asyncio.sleep(1)
                else:
                    self.capture.latest.take()
                    self.frames += 1
                if self.args.verbose and time.monotonic() >= next_status:
                    self.status()
                    next_status += 1
                next_tick = max(next_tick + period, time.monotonic())
                await asyncio.sleep(next_tick - time.monotonic())
        finally:
            await self.stop()
            if self.conn is not None:
                await self.conn.close()
            self.capture.stop_event.set()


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
