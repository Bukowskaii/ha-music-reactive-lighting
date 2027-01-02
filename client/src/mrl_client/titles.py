"""Which song a player on this computer says it is playing. Only Windows tells, so far."""

from __future__ import annotations

import asyncio
import importlib
import sys
from collections.abc import Callable

NOTHING = ("", "")
EVERY = 1.0
ANSWER = 10.0  # seconds that Windows gets to answer


class Titles:
    """Asks Windows what its media controls would show."""

    def __init__(self) -> None:
        self._manager = None
        self.supported = sys.platform == "win32"
        self.latest = NOTHING

    async def watch(self, wanted: Callable[[], bool]) -> None:
        """Keep `latest` up to date, but only look while it is wanted."""
        while self.supported:
            self.latest = await self.now() if wanted() else NOTHING
            await asyncio.sleep(EVERY)

    async def now(self) -> tuple[str, str]:
        """Title and artist of what is playing; both empty if nothing is, or if it can't be told."""
        if not self.supported:
            return NOTHING
        try:
            async with asyncio.timeout(ANSWER):
                return await self._ask()
        except ImportError:
            self.supported = False
        except Exception:  # the player was closed just now, or Windows doesn't answer
            self._manager = None
        return NOTHING

    async def _ask(self) -> tuple[str, str]:
        # in a thread, because loading it the first time would hold up the frames
        control = await asyncio.to_thread(importlib.import_module, "winrt.windows.media.control")
        if self._manager is None:
            kind = control.GlobalSystemMediaTransportControlsSessionManager
            self._manager = await kind.request_async()
        current = self._manager.get_current_session()
        for player in [*([current] if current else []), *self._manager.get_sessions()]:
            status = player.get_playback_info().playback_status
            if status == control.GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING:
                song = await player.try_get_media_properties_async()
                if song.title:
                    return song.title, song.artist or ""
        return NOTHING
