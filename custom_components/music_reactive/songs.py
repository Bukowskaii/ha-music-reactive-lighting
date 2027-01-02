"""Known songs: the levels of music heard before, and finding it again by its sound.

The client sends every 21 ms of sound as one block: a 32-bit word (its fingerprint) and four bytes of
levels. Unknown music is recorded, and its last second is looked up. Once found, the place in the song
moves along with the music, and the levels a little further on are what the lights need next.

Home Assistant often runs from an SD card, so the files are touched as little as possible: every fourth
word of all songs is in memory, a song is read once when it starts, and written once when it is new.

Nothing in here knows Home Assistant; store.py does the waiting for the disk.
"""

from __future__ import annotations

import calendar
import contextlib
import io
import json
import os
import shutil
import struct
import time
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RATE = 48000 / 1024  # blocks per second
BLOCK = np.dtype([("word", "<u4"), ("level", "u1", (4,))])  # levels: bass, whole mix, colour, flags
BEAT, SOUND = 1, 2  # flags

FIND = 46  # blocks of sound needed to find a place (1 s)
FIND_LIMIT = 0.25  # share of the bits that may differ
FIND_EVERY = 8
FIND_LATER = 24  # the same once the music has been unknown for a while
FOLLOW = 23  # blocks compared to see whether the place is still right (0.5 s)
FOLLOW_LIMIT = 0.35
FOLLOW_EVERY = 4
FOLLOW_MISSES = 3
MIN_LEFT = 70  # a place this close to the end of its song is of no use (1.5 s)
OVERLAP = 128  # a recording starts with this much of what came before it (2.7 s)
QUIET = 47  # this much silence ends a recording (1 s)
SHORTEST = round(30 * RATE)
LONGEST = round(600 * RATE)
MISSING = round(5 * RATE)  # a part this long is added to the saved song it is missing from
EDGE = round(3 * RATE)  # "at the start" or "at the end" of a song: this close
CHUNK = round(10 * RATE)  # what is being recorded can be found in steps of this length
COMMON = 100  # words found in more places than this don't tell places apart
MOST = 5000  # places compared in one search

STEP = 4  # one word in this many stays in memory
VOTES = 2  # so many of them have to agree before a song is read
KEEP = 6  # songs in memory
READS = 6  # songs read in a minute because of their sound, at most

LIMIT = round(55 * 3600 * RATE)  # blocks in all files together: about 1000 songs, 35 MB
MIN_FREE = 300_000_000  # bytes; nothing is saved on a disk with less room

_ONE_BIT = np.concatenate([[0], 1 << np.arange(32)]).astype(np.uint32)
_SLOT = 13  # bits for the place in a song: LONGEST / STEP fits in


def nearby(words: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The words as they are and with any one bit changed, sorted, and the block each belongs to."""
    different, block = np.unique(words, return_index=True)  # a steady tone gives the same word all the time
    near = (different ^ _ONE_BIT[:, None]).ravel()
    order = np.argsort(near)
    return near[order], block[order % len(different)]


def _look_up(keys: np.ndarray, near: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Where in the sorted `keys` the `near` words are: pairs of a position in near and one in keys."""
    low = np.searchsorted(keys, near)
    count = np.searchsorted(keys, near, side="right") - low
    count[count > COMMON] = 0
    if count.sum() > MOST:  # the rarest words say most
        order = np.argsort(count, kind="stable")
        count[order[np.cumsum(count[order]) > MOST]] = 0
    which = np.repeat(np.arange(len(near)), count)
    first = np.cumsum(count) - count
    return which, np.arange(len(which)) - first[which] + low[which]


def _sounding(levels: np.ndarray) -> bool:
    return bool((levels[:, 3] & SOUND > 0).mean() > 0.5)


class Piece:
    """A stretch of music in memory: a saved song, or what is being recorded.

    Files hold the words of even places only, so nothing may rely on the others.
    """

    def __init__(self, title: str = "", artist: str = "", blocks: np.ndarray | None = None) -> None:
        self.title = title
        self.artist = artist
        self.n = 0
        self._blocks = np.zeros(CHUNK, BLOCK)
        self._index: list[tuple[int, np.ndarray, np.ndarray]] = []  # (end, sorted words, their places)
        if blocks is not None:
            self._blocks, self.n = blocks, len(blocks)
            self.index()

    @property
    def words(self) -> np.ndarray:
        return self._blocks["word"][: self.n]

    @property
    def levels(self) -> np.ndarray:
        return self._blocks["level"][: self.n]

    @property
    def blocks(self) -> np.ndarray:
        return self._blocks[: self.n]

    @property
    def indexed(self) -> int:
        return self._index[-1][0] if self._index else 0

    def append(self, blocks: np.ndarray) -> None:
        end = self.n + len(blocks)
        if end > len(self._blocks):
            self._blocks = np.concatenate([self.blocks, np.zeros(max(self.n, len(blocks)), BLOCK)])
        self._blocks[self.n : end] = blocks
        self.n = end

    def cut(self, end: int) -> None:
        self.n = min(self.n, end)

    def index(self) -> None:
        """Make everything up to now findable."""
        places = np.arange(self.indexed + self.indexed % 2, self.n, 2)
        places = places[self.levels[places, 3] & SOUND > 0]
        words = self.words[places]
        order = np.argsort(words, kind="stable")
        self._index.append((self.n, words[order], places[order]))

    def find(self, words: np.ndarray, near: tuple[np.ndarray, np.ndarray]) -> tuple[float, int] | None:
        """The place of these words, at least MIN_LEFT from the end, and the share of bits that differ."""
        found = []
        for _, keys, places in self._index:
            which, at = _look_up(keys, near[0])
            found.append(places[at] - near[1][which])
        first = np.unique(np.concatenate(found)) if found else np.empty(0, int)
        first = first[(first >= 0) & (first + len(words) + MIN_LEFT <= self.n)]
        if not len(first):
            return None
        which = (first & 1)[:, None] + np.arange(0, len(words) - 1, 2)  # only even places have a word
        places = first[:, None] + which
        differ = np.bitwise_count(self.words[places] ^ words[which]).sum(axis=1) / (32 * which.shape[1])
        differ[(self.levels[places, 3] & SOUND > 0).mean(axis=1) <= 0.5] = 1.0
        best = int(np.argmin(differ))
        return (float(differ[best]), int(first[best]) + len(words) - 1) if differ[best] < FIND_LIMIT else None


# --- files ---------------------------------------------------------------------------------------
#
# A file has these parts, all numbers little-endian:
#   the header (_HEAD)
#   the details: title and artist, as JSON
#   the words of blocks 0, 4, 8... (all that is needed for the index), then those of 2, 6, 10...
#   the levels of all blocks, 0 to 63, and their flags: first every bass level, then every level of the whole
#   mix, every colour and all flags, each as the difference from the one before, compressed with zlib

# What reading a file can raise if it is damaged, or not a song at all
DAMAGED = (ValueError, KeyError, TypeError, RecursionError, struct.error, zlib.error)
_HEAD = struct.Struct("<8sIII")  # what it is, blocks, length of the details, length of the levels
_MAGIC = b"MRLsong2"
_FINEST = 63  # levels are saved in this many steps
_DETAILS = 4096  # bytes; names of 200 characters need less


@dataclass
class Saved:
    """What is known about a file without reading its music."""

    path: Path
    title: str
    artist: str
    blocks: int
    size: int  # bytes
    used: float

    @property
    def seconds(self) -> float:
        return self.blocks / RATE

    @property
    def name(self) -> tuple[str, str]:
        """To compare songs by."""
        return _name(self.title, self.artist)


def write_song(directory: Path, piece: Piece, flush: bool = False) -> Saved | None:
    """Save a song in a new file, in one go. None if the disk is nearly full.

    With `flush`, it is on the disk afterwards and not only on its way there.
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if shutil.disk_usage(directory).free < MIN_FREE:
        return None
    details = {"title": piece.title, "artist": piece.artist}
    details = json.dumps(details, ensure_ascii=False).encode(errors="replace")  # at most _DETAILS bytes
    path = directory / f"{time.time_ns():016x}.song"
    part = path.with_suffix(".part")
    levels = _pack(piece.levels)
    data = _HEAD.pack(_MAGIC, piece.n, len(details), len(levels)) + details
    data += piece.words[::STEP].tobytes() + piece.words[2::STEP].tobytes() + levels
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _BINARY, 0o600), "wb") as file:
        file.write(data)
        if flush:
            file.flush()
            os.fsync(file.fileno())
    part.replace(path)
    return Saved(path, piece.title, piece.artist, piece.n, len(data), time.time())


def _pack(levels: np.ndarray) -> bytes:
    steps = levels.copy()
    steps[:, :3] = np.rint(levels[:, :3] * (_FINEST / 255))
    steps[1:] -= steps[:-1].copy()
    return zlib.compress(steps.T.tobytes())


def _unpack(data: bytes, blocks: int) -> np.ndarray:
    unpacker = zlib.decompressobj()
    raw = unpacker.decompress(data, 4 * blocks)  # never more, whatever the file says
    if unpacker.decompress(unpacker.unconsumed_tail, 1) or not unpacker.eof:
        raise ValueError("damaged")
    steps = np.cumsum(np.frombuffer(raw, np.uint8).reshape(4, blocks), axis=1, dtype=np.uint8).T
    levels = steps.copy()
    levels[:, :3] = np.rint(np.minimum(steps[:, :3], _FINEST) * (255 / _FINEST))
    return levels


def _read_head(file, size: int) -> tuple[int, dict]:
    magic, blocks, length, packed = _HEAD.unpack(file.read(_HEAD.size))
    if magic != _MAGIC or not 0 < blocks <= LONGEST + 2 * OVERLAP or length > _DETAILS:
        raise ValueError("not a song")
    details = json.loads(file.read(length))
    if size != _HEAD.size + length + 4 * len(range(0, blocks, 2)) + packed:
        raise ValueError("incomplete")
    return blocks, details


def read_details(path: Path) -> tuple[Saved, np.ndarray]:
    """The details of a file and every STEP-th word. Raises OSError or one of DAMAGED."""
    with path.open("rb", buffering=1 << 15) as file:
        about = os.fstat(file.fileno())
        blocks, details = _read_head(file, about.st_size)
        words = np.frombuffer(file.read(4 * len(range(0, blocks, STEP))), "<u4")
    title, artist = str(details["title"]), str(details["artist"])
    return Saved(path, title, artist, blocks, about.st_size, about.st_mtime), words


def read_song(path: Path) -> Piece:
    """A whole file. Raises OSError or one of DAMAGED."""
    return _parse(path.read_bytes())


def _parse(data: bytes) -> Piece:
    file = io.BytesIO(data)
    blocks, details = _read_head(file, len(data))
    music = np.zeros(blocks, BLOCK)
    for first in (0, 2):
        places = music["word"][first::STEP]
        places[:] = np.frombuffer(file.read(4 * len(places)), "<u4")
    music["level"] = _unpack(file.read(), blocks)
    return Piece(str(details["title"]), str(details["artist"]), music)


_BINARY = getattr(os, "O_BINARY", 0)


# --- export and import ---------------------------------------------------------------------------


class Export:
    """A zip file of songs, made piece by piece so that it never has to be on a disk or whole in memory."""

    def __init__(self) -> None:
        self._out = _Collector()
        self._zip = zipfile.ZipFile(self._out, "w")  # not compressed again
        self._count = 0

    def add(self, song: Saved) -> bytes:
        """The next piece of the zip file. A song that can't be read is left out."""
        with contextlib.suppress(OSError):
            data = song.path.read_bytes()
            self._count += 1
            # the date is when it was last played
            info = zipfile.ZipInfo(f"{self._count:04}.song", time.gmtime(max(song.used, 1e9))[:6])
            self._zip.writestr(info, data)
        return self._out.take()

    def close(self) -> bytes:
        self._zip.close()
        return self._out.take()


class _Collector:
    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        """Part of what zipfile expects."""

    def take(self) -> bytes:
        data, self._parts = b"".join(self._parts), []
        return data


_MOST_FILES = LIMIT // SHORTEST + 1  # no export has more
_VERSIONS = 20  # so many saved songs with the same title are compared with an imported one
_END = struct.Struct("<4s4H2LH")  # the last bytes of a zip file
_LARGEST = _HEAD.size + _DETAILS + 7 * (LONGEST + 2 * OVERLAP)  # bytes of one song
_UNREADABLE = (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, *DAMAGED)


@dataclass
class Imported:
    songs: list[tuple[Saved, np.ndarray]]  # with every STEP-th word
    known: int = 0  # here already
    no_room: int = 0
    damaged: int = 0


def _check_zip(path: Path) -> None:
    """ZipFile reads the whole list of contents at once, so see first that it isn't huge."""
    with path.open("rb") as file:
        file.seek(-min(path.stat().st_size, 20 + _END.size), os.SEEK_END)
        locator, end = file.read(20), file.read()
    if len(end) != _END.size or locator.startswith(b"PK\x06\x07"):  # a large one has another list
        raise zipfile.BadZipFile("not an export")
    sign, _, _, _, files, size, _, _ = _END.unpack(end)
    if sign != b"PK\x05\x06" or files > _MOST_FILES or size > 500 * _MOST_FILES:
        raise zipfile.BadZipFile("not an export")


def _exported(path: Path) -> Iterator[tuple[Piece, float] | None]:
    """The songs in an export and when they were last played. None for what isn't one.

    The file can come from anyone. Nothing in it is used as a path, and all sizes are checked.
    """
    _check_zip(path)
    with zipfile.ZipFile(path) as file:
        for info in file.infolist():
            try:
                if info.file_size > _LARGEST or info.compress_type not in (
                    zipfile.ZIP_STORED,
                    zipfile.ZIP_DEFLATED,
                ):
                    raise ValueError("not ours")
                piece = _parse(file.read(info))
                piece.title, piece.artist = _printable(piece.title), _printable(piece.artist)
                used = calendar.timegm((*info.date_time, 0, 0, 0))
            except _UNREADABLE:
                yield None
            else:
                yield piece, min(float(used), time.time())


def _printable(name: str) -> str:
    return "".join(c for c in name if c.isprintable()).strip()[:200]


def _covers(old: Piece, new: Piece) -> bool:
    """Whether all of a song is in another one."""
    if np.array_equal(old.words, new.words):
        return True
    # The places of two recordings can lie half a step apart, so that their words can't be compared.
    if (
        new.title
        and _name(old.title, old.artist) == _name(new.title, new.artist)
        and abs(old.n - new.n) < EDGE
    ):
        return True
    found = []
    for start in np.linspace(0, new.n - FIND - MIN_LEFT, 10).astype(int).tolist():
        if _sounding(new.levels[start : start + FIND]):
            words = new.words[start : start + FIND]
            found.append(old.find(words, nearby(words)) is not None)
    return len(found) > 0 and sum(found) >= 0.8 * len(found)


def import_songs(path: Path, directory: Path, index: Index, saved: dict[int, Saved], room: int) -> Imported:
    """Save the songs of an export that aren't here yet, as long as there is room (in blocks).

    Raises OSError or zipfile.BadZipFile if the file is not an export at all.
    """
    result, seen = Imported([]), set()
    for one in _exported(path):
        if one is None or one[0].n < SHORTEST:
            result.damaged += 1
            continue
        piece, used = one
        slots = {
            index.nominate(nearby(piece.words[start : start + FIND]))
            for start in (piece.n // 4, piece.n // 2, 3 * piece.n // 4)
        }
        name = _name(piece.title, piece.artist)
        slots |= set([slot for slot, song in saved.items() if piece.title and song.name == name][:_VERSIONS])
        words = piece.words[::STEP].tobytes()
        known = words in seen  # the file holds it twice
        for slot in slots & saved.keys():
            with contextlib.suppress(OSError, *DAMAGED):
                known = known or _covers(read_song(saved[slot].path), piece)
        song = None
        if not known and piece.n <= room:
            with contextlib.suppress(OSError):
                song = write_song(directory, piece)
        if known:
            result.known += 1
        elif song is None:
            result.no_room += 1
        else:
            room -= piece.n
            seen.add(words)
            song.used = used
            mark_used([song])
            result.songs.append((song, piece.words[::STEP].copy()))
    return result


# --- all songs together --------------------------------------------------------------------------


class Index:
    """Every STEP-th word of all songs. It is never changed, only replaced, so any thread can read it."""

    def __init__(self, keys: np.ndarray | None = None, places: np.ndarray | None = None) -> None:
        self.keys = np.empty(0, np.uint32) if keys is None else keys
        self.places = np.empty(0, np.uint32) if places is None else places  # slot and place in the song

    @staticmethod
    def of(songs: Iterable[tuple[int, np.ndarray]]) -> Index:
        keys, places = [np.empty(0, np.uint32)], [np.empty(0, np.uint32)]
        for slot, words in songs:
            keys.append(words)
            places.append((slot << _SLOT) + np.arange(len(words), dtype=np.uint32))
        all_keys = np.concatenate(keys)
        order = np.argsort(all_keys, kind="stable")
        return Index(all_keys[order], np.concatenate(places)[order])

    def plus(self, songs: Iterable[tuple[int, np.ndarray]]) -> Index:
        new = Index.of(songs)
        at = np.searchsorted(self.keys, new.keys)
        return Index(np.insert(self.keys, at, new.keys), np.insert(self.places, at, new.places))

    def minus(self, slots: Iterable[int]) -> Index:
        stay = ~np.isin(self.places >> _SLOT, np.fromiter(slots, np.uint32))
        return Index(self.keys[stay], self.places[stay])

    def nominate(self, near: tuple[np.ndarray, np.ndarray]) -> int | None:
        """The song that several of the words point to, at the same place in it."""
        which, at = _look_up(self.keys, near[0])
        places = self.places[at].astype(np.int64)
        start = ((places & ((1 << _SLOT) - 1)) * STEP) - near[1][which]
        start += ((places >> _SLOT) << 20) + FIND  # FIND: a song may have begun before its first block
        start, votes = np.unique(start, return_counts=True)
        if not len(votes) or votes.max() < VOTES:
            return None
        return int(start[votes.argmax()] >> 20)


class Library:
    """What is known about the saved songs. The slot of a song is its number until the next restart."""

    def __init__(self) -> None:
        self.songs: dict[int, Saved] = {}
        self.index = Index()
        self.replaced: dict[int, int] = {}  # songs that are part of a longer one now, and its slot
        self.reads: deque[float] = deque(maxlen=READS)  # when songs were last read because of their sound
        self._next = 0
        self._used: set[int] = set()

    @staticmethod
    def load(directory: Path) -> Library:
        """Read the details of all files. Damaged ones are deleted."""
        library = Library()
        words = {}
        for path in [*directory.glob("*.song"), *directory.glob("*.part")]:
            try:
                saved, sample = read_details(path)
            except OSError:
                continue
            except DAMAGED:
                with contextlib.suppress(OSError):
                    path.unlink()
                continue
            slot = library.new_slot()
            library.songs[slot], words[slot] = saved, sample
        library.index = Index.of(words.items())
        return library

    def new_slot(self) -> int:
        self._next += 1
        return self._next

    @property
    def blocks(self) -> int:
        return sum(song.blocks for song in self.songs.values())

    def now(self, slots: Iterable[int]) -> list[int]:
        """These songs, and the ones they have become part of since someone picked them."""
        found = set()
        for slot in slots:
            while slot is not None:
                found.add(slot)
                slot = self.replaced.get(slot)
        return sorted(found & self.songs.keys())

    def titled(self, title: str, artist: str) -> list[int]:
        """The songs with this title, the last used first."""
        name = _name(title, artist)
        found = [slot for slot, song in self.songs.items() if song.name == name]
        return sorted(found, key=lambda slot: -self.songs[slot].used)

    def use(self, slot: int) -> None:
        """Remember that a song was played. It isn't written down until mark_used."""
        if slot in self.songs:
            self.songs[slot].used = time.time()
            self._used.add(slot)

    def take_used(self) -> list[Saved]:
        used, self._used = self._used, set()
        return [self.songs[slot] for slot in used if slot in self.songs]

    def surplus(self, limit: int) -> list[int]:
        """The songs that were unused the longest, as many as are too much."""
        over, slots = self.blocks - limit, []
        for slot in sorted(self.songs, key=lambda slot: self.songs[slot].used):
            if over <= 0:
                break
            over -= self.songs[slot].blocks
            slots.append(slot)
        return slots


def _name(title: str, artist: str) -> tuple[str, str]:
    return title.casefold(), artist.casefold()


def mark_used(songs: list[Saved]) -> None:
    """Write down when the songs were last played."""
    for song in songs:
        with contextlib.suppress(OSError):
            os.utime(song.path, (song.used, song.used))


# --- following the music -------------------------------------------------------------------------


class Follower:
    """Finds the music among the known songs and follows it; records what isn't there yet."""

    def __init__(
        self,
        library: Library,
        load: Callable[[int], None],
        save: Callable[[int, Piece, list[int]], None],
    ) -> None:
        """`load` has to read a song and pass it to loaded(). `save` has to write one, and then delete the
        ones it replaces. Neither may wait.
        """
        self.library = library
        self._load = load
        self._save = save
        self.save_untitled = False
        self.pieces: dict[int, Piece] = {}  # the songs in memory, the last used last
        self.piece: Piece | None = None  # the one that is playing...
        self.place = 0  # ...and where in it the newest block is
        self.recording: Piece | None = None
        # the song that had just ended when the recording began, and the recording's first block in it
        self._before: tuple[Piece, int] | None = None
        self._name = ("", "")
        self._deleted: str | None = (
            None  # the title of what is playing, if it was deleted: don't save it again
        )
        self._loading: set[int] = set()
        self._blocks = np.zeros(OVERLAP, BLOCK)  # the newest ones
        self._have = 0  # how many of them follow on from each other
        self._own = 0  # how many of them may be saved under this title
        self._quiet = 0
        self._misses = 0
        self._followed = 0
        self._searched = 0
        self._sent = -1  # the last place whose levels were handed out

    def playing(self, title: str, artist: str) -> None:
        """What a player says is on. Another title ends the recording, and its songs are read."""
        if (title, artist) == self._name:
            return
        self.stop_recording()
        if title and not self._name[0] and not self.save_untitled:
            self._own = 0  # what came before has no title, so it isn't to be saved
        if title and title.casefold() != self._deleted:
            self._deleted = None
        self._name = (title, artist)
        if title:
            for slot in self.library.titled(title, artist)[: KEEP // 2]:
                self._want(slot)

    def _want(self, slot: int) -> None:
        if slot not in self.pieces and slot not in self._loading:
            self._loading.add(slot)
            self._load(slot)

    def loaded(self, slot: int, piece: Piece | None) -> None:
        """A song was read, or could not be."""
        self._loading.discard(slot)
        if piece is not None and slot in self.library.songs:
            self._keep(slot, piece)

    def _keep(self, slot: int, piece: Piece) -> None:
        self.pieces.pop(slot, None)
        self.pieces[slot] = piece
        for old in [s for s, p in self.pieces.items() if p is not self.piece][
            : max(0, len(self.pieces) - KEEP)
        ]:
            del self.pieces[old]

    def deleted(self, songs: dict[int, Saved], everything: bool = False) -> None:
        """These songs were deleted. If the one playing is among them, it isn't saved again now."""
        gone = [self.pieces.pop(slot, None) for slot in (list(self.pieces) if everything else songs)]
        playing = self.piece is not None and any(piece is self.piece for piece in gone)
        named = self._name[0] and any(song.name == _name(*self._name) for song in songs.values())
        if everything or playing or named:
            self.stop_recording(keep=False)
            self.piece = None
            self._deleted = self._name[0].casefold()

    def feed(self, blocks: np.ndarray) -> None:
        """Take in the newest blocks."""
        for k in range(0, len(blocks), FIND_EVERY):  # a slow client sends many at once
            self._feed(blocks[k : k + FIND_EVERY])

    def _feed(self, blocks: np.ndarray) -> None:
        count = len(blocks)
        self._blocks = np.concatenate([self._blocks[count:], blocks])
        for sound in (blocks["level"][:, 3] & SOUND).tolist():
            self._quiet = 0 if sound else self._quiet + 1
            self._have = min(self._have + 1, OVERLAP) if self._quiet < QUIET else 0
            if self._quiet >= QUIET:
                self._deleted = None  # a pause: what comes next is played anew
        self._own = min(self._own + count, OVERLAP)

        was = self.piece
        if self.piece is not None:
            self.place += count
            self._followed += count
            if self.place >= self.piece.n:
                self.piece = None
            elif self._followed >= FOLLOW_EVERY:
                self._followed = 0
                self._follow()
        self._searched += count
        unknown = self.piece is None
        every = FIND_LATER if unknown and self.recording and self.recording.n > 2 * CHUNK else FIND_EVERY
        if self._searched >= every and (unknown or self.piece.n - self.place < MIN_LEFT):
            self._searched = 0
            self._find(count)
        ended = was if was is not None and self.piece is None and was.n - self.place < EDGE else None
        self._record(blocks, ended)

    def _follow(self) -> None:
        """Check that the music is still at this place. A block can get lost, so look on either side too."""
        first = self.place - FOLLOW + 1
        words, levels = self._blocks["word"][-FOLLOW:], self._blocks["level"][-FOLLOW:]
        differ = []
        for shift in (0, -1, 1):
            start = first + shift
            there = self.piece.words[max(0, start) : self.place + shift + 1]
            if len(there) < FOLLOW:
                differ.append(1.0)
                continue
            there, here = there[start % 2 :: 2], words[start % 2 :: 2]  # only even places have a word
            differ.append(np.bitwise_count(there ^ here).sum() / (32 * len(here)))
        best = int(np.argmin(differ))
        if differ[0] - differ[best] < 0.03:
            best = 0  # not clearly better: stay
        if _sounding(levels):
            right = differ[best] <= FOLLOW_LIMIT
        else:  # paused, unless the song is silent here too
            right, best = not _sounding(self.piece.levels[max(0, first) : self.place + 1]), 0
        self._misses = 0 if right else self._misses + 1
        if right:
            self.place += (0, -1, 1)[best]
        if self._misses >= FOLLOW_MISSES:
            self.piece = None

    def _find(self, count: int) -> None:
        """Look for the newest music, of which `count` blocks aren't in the recording yet."""
        if self._have < FIND or not _sounding(self._blocks["level"][-FIND:]):
            return
        words = self._blocks["word"][-FIND:]
        near = nearby(words)
        found = []
        for piece in [*self.pieces.values(), *([self.recording] if self.recording else [])]:
            if (match := piece.find(words, near)) is not None:
                found.append((match, piece))
        if not found:
            self._ask(self.library.index.nominate(near))
            return
        (_, self.place), self.piece = min(found, key=lambda one: one[0])
        self._misses = self._followed = 0
        self._sent = -1
        if self.piece is not self.recording:
            self.stop_recording(found_at=self.place - count)
        for slot, piece in self.pieces.items():
            if piece is self.piece:
                self.library.use(slot)
                self._keep(slot, piece)
                break

    def _ask(self, slot: int | None) -> None:
        """Read the song that the index points to, but not one after another."""
        if slot not in self.library.songs or slot in self.pieces or slot in self._loading:
            return
        now, reads = time.monotonic(), self.library.reads
        if len(reads) < READS or now - reads[0] > 60:
            reads.append(now)
            self._want(slot)

    def _record(self, blocks: np.ndarray, ended: Piece | None) -> None:
        """Record music that isn't in another song. `ended` is the song that ended just now."""
        if self.recording is not None:
            self.recording.append(blocks)
            if self._quiet >= QUIET or self.recording.n >= LONGEST:
                self.stop_recording()
            elif self.recording.n - self.recording.indexed >= CHUNK:
                self.recording.index()
        elif self.piece is None and self._quiet == 0 and self._have and self._deleted is None:
            history = min(self._have, self._own)
            self.recording = Piece(*self._name)
            self.recording.append(self._blocks[OVERLAP - history :])
            first = self.place + 1 - history
            self._before = (ended, first) if ended is not None and 0 < first <= ended.n else None

    def stop_recording(self, keep: bool = True, found_at: int | None = None) -> None:
        """End the recording, and save it if it is long enough.

        If it ends because a song was found, `found_at` is the place in that song of its last block.
        """
        if (piece := self.recording) is None:
            return
        self.recording = None
        joined = keep and self._join(piece, found_at)
        self._before = None
        if joined:
            return
        piece.cut(piece.n - self._quiet)
        if keep and piece.n >= SHORTEST and (piece.title or self.save_untitled):
            piece.index()
            slot = self.library.new_slot()
            self._keep(slot, piece)
            self._save(slot, piece, [])
        elif self.piece is piece:
            self.piece = None

    def _join(self, piece: Piece, found_at: int | None) -> bool:
        """Add the recording to the saved song that ended before it, began after it, or both.

        So a song that was skipped early, or heard from the middle, is complete after the next play, and
        still one file.
        """
        slots = {
            id(p): slot
            for slot, p in self.pieces.items()
            if slot in self.library.songs and _name(p.title, p.artist) == _name(piece.title, piece.artist)
        }
        parts, old = [], []
        end, missing = piece.n - self._quiet, piece.n - self._quiet
        if self._before is not None and id(self._before[0]) in slots:
            before, first = self._before
            parts.append(before.blocks[:first])
            old.append(slots[id(before)])
            missing -= before.n - first
        begins = found_at is not None and found_at < EDGE and self._ran_into(piece, found_at)
        if begins and slots.get(id(self.piece), old) not in (old, *old):
            end = piece.n - 1 - found_at
            end -= (end + sum(map(len, parts))) % 2  # the saved one has to begin at an even place
            missing -= piece.n - self._quiet - end
            old.append(slots[id(self.piece)])
            parts += [piece.blocks[: max(0, end)], self.piece.blocks]
        else:
            parts.append(piece.blocks[:end])
        if not piece.title or not old or missing < MISSING or sum(map(len, parts)) > LONGEST:
            return False
        joined = Piece(piece.title, piece.artist, np.concatenate(parts))
        if slots.get(id(self.piece)) in old:
            self.place += joined.n - self.piece.n
            self.piece = joined
        for slot in old:
            del self.pieces[slot]
        slot = self.library.new_slot()
        self._keep(slot, joined)
        self._save(slot, joined, old)
        return True

    def _ran_into(self, piece: Piece, found_at: int) -> bool:
        """Whether the recording goes on into the very start of the song, and not with a jump into it."""
        # the last second isn't compared: it was, to find the song
        places = np.arange(0, found_at + 1 - FIND + FIND_EVERY, 2)
        here = piece.n - 1 - found_at + places
        places, here = places[here >= 0], here[here >= 0]
        sounds = np.stack([self.piece.levels[places, 3], piece.levels[here, 3]]) & SOUND > 0
        differ = np.bitwise_count(self.piece.words[places] ^ piece.words[here])
        differ[sounds[0] != sounds[1]] = 16  # like any two sounds
        differ = differ[sounds.any(axis=0)]
        return len(differ) < 4 or differ.mean() <= 32 * FOLLOW_LIMIT

    def forget(self) -> None:
        """Drop what is being recorded and start afresh."""
        self.stop_recording(keep=False)
        self.piece = None
        self._have = 0

    def ahead(self, age: float, seconds: float) -> tuple[np.ndarray, float] | None:
        """The levels due in `seconds`, and exactly how far off they are, if the newest block is `age` old."""
        if self.piece is None:
            return None
        due = self.place + int((age + seconds) * RATE)
        if due >= self.piece.n:
            return None
        last, self._sent = self._sent, due
        # The loudest since the last time, so that no hit falls between two of them.
        new = self.piece.levels[last + 1 if due - 10 < last < due else due : due + 1]
        bass, whole, _, _ = new.max(axis=0)
        beat = int(np.bitwise_or.reduce(new[:, 3])) & BEAT
        levels = np.array([bass, whole, self.piece.levels[due, 2], beat])
        return levels, max(0.0, min((due - self.place) / RATE - age, seconds))
