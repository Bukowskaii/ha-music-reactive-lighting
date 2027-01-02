"""The saved songs. What takes time runs outside the event loop, and one change is made at a time."""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
from collections.abc import Callable, Coroutine, Iterable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .songs import (
    DAMAGED,
    LIMIT,
    STEP,
    Follower,
    Imported,
    Library,
    Piece,
    Saved,
    import_songs,
    mark_used,
    read_song,
    write_song,
)

_LOGGER = logging.getLogger(__name__)


class Store:
    """Reads, writes and deletes songs, and keeps the library in memory up to date."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        # Home Assistant leaves this folder out of its backups.
        self.directory = Path(hass.config.path(".cache", DOMAIN))
        self.library: Library | None = None
        self._lock = asyncio.Lock()
        self._follower: Follower | None = None  # of the running session
        self._saving: set[int] = set()  # songs that are about to be written
        self._tasks: set[asyncio.Task] = set()
        self._told = False
        self._offer: tuple[str, list[int]] | None = None

    async def load(self) -> Library:
        if self.library is not None:
            return self.library
        async with self._lock:
            if self.library is None:
                self.library = await self._hass.async_add_executor_job(Library.load, self.directory)
            return self.library

    @callback
    def follow(self) -> Follower:
        """Something that finds the music among the saved songs, which have to be loaded."""
        self._follower = Follower(self.library, self._start_read, self._start_save)
        return self._follower

    @callback
    def _run(self, job: Coroutine[Any, Any, None]) -> None:
        task = self._hass.async_create_task(job)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def settle(self) -> None:
        """Wait until everything that has to be written is on the disk."""
        while self._tasks:
            await asyncio.wait(self._tasks)

    @callback
    def _start_read(self, slot: int) -> None:
        self._run(self._read(self._follower, slot))

    async def _read(self, follower: Follower, slot: int) -> None:
        song, piece = self.library.songs.get(slot), None
        if song is not None:
            try:
                piece = await self._hass.async_add_executor_job(read_song, song.path)
            except (FileNotFoundError, *DAMAGED) as e:
                _LOGGER.debug("Can't use %s: %r", song.path, e)
                await self._remove([slot])
            except OSError as e:  # the song itself may be fine: try again later
                _LOGGER.debug("Can't read %s: %r", song.path, e)
        follower.loaded(slot, piece)

    @callback
    def _start_save(self, slot: int, piece: Piece, replaces: list[int]) -> None:
        self._saving.add(slot)
        self._run(self._save(slot, piece, replaces))

    async def _save(self, slot: int, piece: Piece, replaces: list[int]) -> None:
        job = self._hass.async_add_executor_job
        async with self._lock:
            if slot not in self._saving or any(old not in self.library.songs for old in replaces):
                self._saving.discard(slot)
                return  # it was deleted in the meantime
            self._saving.remove(slot)
            try:
                # The ones it replaces are deleted below, and the power may fail just then.
                saved = await job(write_song, self.directory, piece, bool(replaces))
                reason = "less than 300 MB is free on the disk"
            except OSError as e:
                saved, reason = None, str(e)
            if saved is None:
                if not self._told:
                    self._told = True
                    _LOGGER.warning("Songs are not being saved: %s", reason)
                return
            self.library.index = await job(self.library.index.plus, [(slot, piece.words[::STEP])])
            self.library.songs[slot] = saved
            self.library.replaced |= dict.fromkeys(replaces, slot)
        if replaces:
            await self._remove(replaces)
        if surplus := self.library.surplus(LIMIT):
            await self._remove(surplus)

    async def delete(self, slots: Iterable[int] | None = None) -> None:
        """Delete songs, or all of them, because the user wants to."""
        await self.load()
        await self._remove(slots or [], wanted=True, everything=slots is None)

    async def _remove(self, slots: Iterable[int], wanted: bool = False, everything: bool = False) -> None:
        library = self.library
        async with self._lock:
            if everything:
                slots = list(library.songs)  # another one may have been saved in the meantime
                self._saving.clear()
            elif wanted:
                slots = library.now(slots)
            gone = {slot: library.songs.pop(slot) for slot in slots if slot in library.songs}
            if wanted and self._follower is not None:
                self._follower.deleted(gone, everything)
            library.index = await self._hass.async_add_executor_job(library.index.minus, list(gone))
            await self._hass.async_add_executor_job(_unlink, [song.path for song in gone.values()])

    async def import_file(self, get_file: Callable[[], AbstractContextManager[Path]]) -> Imported:
        """Add the songs of an export. Raises OSError, ValueError or zipfile.BadZipFile if it isn't one.

        This goes on if the caller is cancelled, because what is on the disk has to be in the library too.
        """
        return await asyncio.shield(self._hass.async_create_task(self._import(get_file)))

    async def _import(self, get_file: Callable[[], AbstractContextManager[Path]]) -> Imported:
        library = await self.load()

        def job() -> Imported:
            with get_file() as path:
                room = LIMIT - library.blocks
                return import_songs(path, self.directory, library.index, dict(library.songs), room)

        async with self._lock:
            result = await self._hass.async_add_executor_job(job)
            new = {library.new_slot(): song for song in result.songs}
            words = [(slot, sample) for slot, (_, sample) in new.items()]
            library.index = await self._hass.async_add_executor_job(library.index.plus, words)
            library.songs |= {slot: saved for slot, (saved, _) in new.items()}
        return result

    @callback
    def offer_export(self, slots: list[int]) -> str:
        """Returns a key that the songs can be fetched with. Only the last one offered is valid."""
        self._offer = (secrets.token_urlsafe(16), slots)
        return self._offer[0]

    @callback
    def export(self, key: str) -> list[Saved] | None:
        if self.library is None or self._offer is None or not secrets.compare_digest(key, self._offer[0]):
            return None
        return [self.library.songs[slot] for slot in self.library.now(self._offer[1])]

    @callback
    def write_used(self) -> None:
        """Write down which songs were played. Once after a session, to spare the disk."""
        self._run(self._write_used())

    async def _write_used(self) -> None:
        if self.library is not None and (songs := self.library.take_used()):
            await self._hass.async_add_executor_job(mark_used, songs)

    async def remove(self) -> None:
        """Delete everything, also the folder."""
        await self.delete()
        await self._hass.async_add_executor_job(shutil.rmtree, self.directory, True)


def _unlink(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            _LOGGER.warning("Could not delete a saved song, it will be back after a restart: %s", e)


@callback
def get_store(hass: HomeAssistant) -> Store:
    data = hass.data.setdefault(DOMAIN, {"session": None})
    if "store" not in data:
        data["store"] = Store(hass)
    return data["store"]
