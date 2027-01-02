"""Recognising, saving and following songs, without Home Assistant."""

import io
import os
import struct
import time
import zipfile

import numpy as np
import pytest

from custom_components.music_reactive import songs
from custom_components.music_reactive.songs import (
    BLOCK,
    RATE,
    SOUND,
    STEP,
    Export,
    Follower,
    Library,
    Piece,
    import_songs,
    mark_used,
    read_song,
    write_song,
)


def _song(seed: int, seconds: float) -> np.ndarray:
    """Fingerprints that change a few bits at a time, as those of music do."""
    rng = np.random.default_rng(seed)
    n = round(seconds * RATE)
    blocks = np.zeros(n, BLOCK)
    word, words = rng.integers(0, 1 << 32), []
    for flips in rng.integers(0, 32, (n, 6)).tolist():
        for bit in flips:
            word ^= 1 << bit
        words.append(word)
    blocks["word"] = words
    blocks["level"] = rng.integers(0, 256, (n, 4))
    blocks["level"][:, 3] = SOUND
    return blocks


def _again(blocks: np.ndarray, wrong: float = 0.08) -> np.ndarray:
    """The same music another time: some of the bits differ."""
    rng = np.random.default_rng(99)
    flips = (rng.random((len(blocks), 32)) < wrong) @ (1 << np.arange(32, dtype=np.uint64))
    blocks = blocks.copy()
    blocks["word"] ^= flips.astype(np.uint32)
    return blocks


def _quiet(seconds: float) -> np.ndarray:
    return np.zeros(round(seconds * RATE), BLOCK)


class Player:
    """Plays blocks to a follower, and does its reading and writing at once."""

    def __init__(self, directory) -> None:
        self.directory = directory
        self.reads: list[int] = []
        self.library = Library.load(directory) if directory.exists() else Library()
        self.follower = Follower(self.library, self._read, self._save)

    def _read(self, slot: int) -> None:
        self.reads.append(slot)
        self.follower.loaded(slot, read_song(self.library.songs[slot].path))

    def _save(self, slot: int, piece: Piece, replaces: list[int]) -> None:
        self.library.songs[slot] = write_song(self.directory, piece)
        self.library.index = self.library.index.plus([(slot, piece.words[::STEP])]).minus(replaces)
        for old in replaces:
            self.library.songs.pop(old).path.unlink()

    def play(self, *parts: np.ndarray, title: str = "") -> list[tuple[Piece, int] | None]:
        """The song and the place in it after each frame."""
        self.follower.playing(title, "Band" if title else "")
        places, sound = [], np.concatenate(parts)
        for k in range(0, len(sound), 2):
            self.follower.feed(sound[k : k + 2])
            piece = self.follower.piece
            places.append((piece, self.follower.place) if piece else None)
        return places

    def stop(self) -> None:
        self.follower.stop_recording()

    def delete(self, title: str) -> None:
        gone = {slot: song for slot, song in self.library.songs.items() if song.title == title}
        for slot, song in gone.items():
            del self.library.songs[slot]
            song.path.unlink()
        self.library.index = self.library.index.minus(gone)
        self.follower.deleted(gone)


def _at(seconds: float) -> int:
    return round(seconds * RATE / 2)


@pytest.fixture(scope="module")
def music():
    return [_song(seed, 45) for seed in range(3)]


@pytest.fixture
def learned(tmp_path, music):
    player = Player(tmp_path / "songs")
    assert not any(player.play(music[0], _quiet(2), title="One"))
    assert not any(player.play(music[1], _quiet(2), title="Two"))
    assert [s.title for s in player.library.songs.values()] == ["One", "Two"]
    return tmp_path / "songs"


@pytest.mark.parametrize("title", ["One", ""])
def test_a_known_song_is_found_and_its_levels_are_known_ahead(learned, music, title):
    player = Player(learned)  # as after a restart
    start = round(12.3 * RATE)
    sound = _again(music[0])[start : start + round(15 * RATE)]
    places = player.play(sound, title=title)
    found = next(k for k, place in enumerate(places) if place)
    assert found < _at(2)
    for k, (piece, place) in enumerate(places[found:-1], found):
        assert (piece.title, place) == ("One", start + 2 * k + 1)
    levels, ahead = player.follower.ahead(0.02, 0.5)
    due = places[-1][1] + round((0.02 + ahead) * RATE)
    assert 0.45 <= ahead <= 0.5
    assert levels[2] == music[0]["level"][due, 2]
    assert len(player.reads) == 1  # that one song, once


def test_the_right_version_of_a_title_is_found(tmp_path, music):
    player = Player(tmp_path / "songs")
    player.play(music[0], _quiet(2), title="One")
    player.play(_quiet(1), title="")
    player.play(music[1], _quiet(2), title="One")  # another version, with the same title
    places = Player(tmp_path / "songs").play(_again(music[1])[: round(10 * RATE)], title="ONE")
    assert places[-1] and np.array_equal(places[-1][0].words[::2], music[1]["word"][::2])


def test_a_wrong_title_does_no_harm(learned, music):
    player = Player(learned)
    places = player.play(_again(music[1])[: round(10 * RATE)], title="One")
    assert places[-1][0].title == "Two"
    player.play(music[2], title="One")
    player.stop()
    assert len(player.library.songs) == 3


def test_playing_a_known_song_writes_nothing(learned, music):
    before = {path: path.stat().st_mtime_ns for path in learned.iterdir()}
    player = Player(learned)
    for _ in range(3):
        player.play(_again(music[0]), _quiet(2), title="One")
        player.play(_again(music[1]), _quiet(2), title="Two")
    player.stop()
    assert {path: path.stat().st_mtime_ns for path in learned.iterdir()} == before
    assert len(player.reads) == 2  # each song once, although each played three times
    mark_used(player.library.take_used())  # after the session
    assert all(path.stat().st_mtime_ns > before[path] for path in learned.iterdir())
    assert not player.library.take_used()


def test_an_unknown_song_is_not_mistaken_for_a_known_one(learned, music):
    player = Player(learned)
    assert not any(player.play(music[2], title="Three"))
    player.stop()
    assert not player.reads
    assert len(list(learned.iterdir())) == 3


def test_a_skip_and_a_pause_are_noticed(learned, music):
    player, second = Player(learned), RATE
    one, two = _again(music[0]), _again(music[1])
    skip = one[round(5 * second) : round(10 * second)], two[round(20 * second) : round(25 * second)]
    places = player.play(*skip, _quiet(3))
    names = [place[0].title if place else "" for place in places]
    assert names[_at(4)] == "One" and names[_at(9)] == "Two"
    assert "One" not in names[_at(5.8) :]  # the old song is let go within 0.8 s
    assert not any(names[_at(11) :])  # and nothing goes on during the pause
    player.stop()
    assert len(player.library.songs) == 2  # nothing new to save


def test_a_song_started_again_is_known_at_once(tmp_path, music):
    player = Player(tmp_path / "songs")
    part = music[0][: round(25 * RATE)]
    places = player.play(part, _again(part), title="One")
    assert not any(places[: _at(25)])
    assert None not in places[_at(28) : _at(42)]


def test_a_new_title_starts_a_new_song(tmp_path, music):
    player = Player(tmp_path / "songs")
    player.play(music[0], title="One")
    player.play(music[1], title="Two")  # no silence in between
    player.stop()
    saved = [(song.title, round(song.seconds)) for song in player.library.songs.values()]
    assert saved == [("One", 45), ("Two", 48)]  # with the overlap


@pytest.mark.parametrize("wanted", [True, False])
def test_sound_without_a_title_is_only_saved_if_wanted(tmp_path, music, wanted):
    player = Player(tmp_path / "songs")
    player.follower.save_untitled = wanted
    player.play(music[0], _quiet(2))
    assert len(player.library.songs) == wanted
    assert (tmp_path / "songs").exists() == wanted


def test_short_sounds_are_not_saved(tmp_path, music):
    player = Player(tmp_path / "songs")
    player.play(music[0][: round(10 * RATE)], _quiet(2), title="One")
    player.stop()
    assert not player.library.songs and not player.follower.pieces


def test_a_deleted_song_does_not_come_back_while_it_plays(learned, music):
    player = Player(learned)
    sound = _again(music[0])
    assert player.play(sound[: round(5 * RATE)], title="One")[-1]
    player.delete("One")
    # not either when the player corrects its details meanwhile
    player.follower.playing("", "")
    player.follower.playing("One", "The Band")
    assert not any(player.play(sound[round(5 * RATE) :], title="One"))
    player.stop()
    assert [song.title for song in player.library.songs.values()] == ["Two"]
    player.play(_quiet(2), sound, title="One")  # the next time it is new again
    player.stop()
    assert len(player.library.songs) == 2


def test_a_song_deleted_before_it_was_read_does_not_come_back(learned, music):
    player = Player(learned)
    player.follower._load = player.reads.append  # the disk is slow
    player.play(_again(music[0])[: round(5 * RATE)], title="One")
    slot, piece = player.reads[0], Piece("One", "Band", music[0])
    player.delete("One")
    player.follower.loaded(slot, piece)
    assert not any(player.play(_again(music[0])[round(5 * RATE) :], title="One"))
    player.stop()
    assert [song.title for song in player.library.songs.values()] == ["Two"]


def test_a_song_holds_nothing_from_before_it_had_a_title(tmp_path, music):
    player = Player(tmp_path / "songs")
    player.play(music[0][: round(40 * RATE)])  # a call, and then music without a pause
    player.play(music[1], title="One")
    player.stop()
    (saved,) = player.library.songs.values()
    assert np.array_equal(read_song(saved.path).words[::2], music[1]["word"][::2])


@pytest.mark.parametrize("fps", [1, 5, 20])
def test_a_skip_is_noticed_at_any_frame_rate(learned, music, fps):
    player = Player(learned)
    player.follower.playing("One", "Band")
    sound = np.concatenate([_again(music[0])[: round(10 * RATE)], music[2]])
    step = round(RATE / fps)
    for k in range(0, round(10.9 * RATE), step):
        player.follower.feed(sound[k : k + step])
        if k + step == round(9 * RATE) // step * step:
            assert player.follower.piece is not None
    player.follower.feed(sound[k + step : k + 2 * step])
    assert player.follower.piece is None


def test_the_songs_unused_the_longest_go_first(learned, music):
    player = Player(learned)
    player.play(music[2], _quiet(2), title="Three")
    now = time.time()
    for slot, song in player.library.songs.items():
        song.used = now - 100 + slot
    player.play(_again(music[0])[: round(5 * RATE)], title="One")
    titles = [player.library.songs[slot].title for slot in player.library.surplus(round(80 * RATE))]
    assert titles == ["Two", "Three"]
    assert player.library.surplus(round(200 * RATE)) == []


def test_damaged_files_are_left_out_and_deleted(learned):
    one, two = sorted(learned.glob("*.song"))
    two.write_bytes(two.read_bytes()[:-100])  # cut short by a power failure
    (learned / "0.song").write_bytes(b"nonsense")
    (learned / "1.part").write_bytes(b"")
    nested = b"[" * 2000 + b"]" * 2000
    (learned / "2.song").write_bytes(songs._HEAD.pack(songs._MAGIC, 1, len(nested), 0) + nested)
    library = Library.load(learned)
    assert [song.path for song in library.songs.values()] == [one]
    assert list(learned.iterdir()) == [one]


def test_a_song_survives_the_disk(tmp_path, music):
    saved = write_song(tmp_path, Piece("Tïtle", "Bänd", music[0]))
    piece = read_song(saved.path)
    assert (piece.title, piece.artist, saved.blocks) == ("Tïtle", "Bänd", len(music[0]))
    assert np.array_equal(piece.words[::2], music[0]["word"][::2])
    differ = np.abs(piece.levels.astype(int) - music[0]["level"])
    assert differ[:, :3].max() <= 2 and differ[:, 3].max() == 0
    again = read_song(write_song(tmp_path, piece).path)  # as when a part is added to it
    assert np.array_equal(again.blocks, piece.blocks)
    if os.name == "posix":
        assert saved.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("letter", ["a", "\U0001f3b5", "\x01", "\ud800"])
def test_any_title_can_be_read_again(tmp_path, music, letter):
    saved = write_song(tmp_path / "songs", Piece(letter * 200, letter * 200, music[0]))
    (song,) = Library.load(tmp_path / "songs").songs.values()
    assert song.path == saved.path
    assert song.title == (letter * 200 if letter != "\ud800" else "?" * 200)


def test_only_even_words_are_saved_and_every_fourth_one_comes_first(tmp_path, music):
    blocks = music[0][:201].copy()
    blocks["word"][1::2] = 0xFFFFFFFF
    saved = write_song(tmp_path, Piece("One", "Band", blocks))
    data = saved.path.read_bytes()
    magic, count, details, packed = struct.unpack_from("<8sIII", data)
    assert (magic, count) == (b"MRLsong2", 201)
    words = np.frombuffer(data[20 + details : -packed], "<u4")
    assert np.array_equal(words, np.concatenate([blocks["word"][::4], blocks["word"][2::4]]))
    assert np.array_equal(songs.read_details(saved.path)[1], blocks["word"][::4])

    piece = read_song(saved.path)
    assert not piece.words[1::2].any()
    for start in (0, 1):  # found wherever the music starts, although half of the words are gone
        heard = blocks["word"][start : start + songs.FIND]
        assert piece.find(heard, songs.nearby(heard)) == (0.0, start + songs.FIND - 1)


def test_nothing_is_written_on_a_full_disk(tmp_path, music, monkeypatch):
    usage = type("Usage", (), {"free": 1000})
    monkeypatch.setattr(songs.shutil, "disk_usage", lambda path: usage)
    assert write_song(tmp_path, Piece("One", "", music[0])) is None
    assert not list(tmp_path.iterdir())


def test_few_songs_are_in_memory_and_few_are_read(tmp_path, music):
    player = Player(tmp_path / "songs")
    short = [_song(seed, 32) for seed in range(10, 22)]
    for k, song in enumerate(short):
        player.play(song, _quiet(1.5), title=f"Song {k}")
    assert len(player.library.songs) == 12 and len(player.follower.pieces) == songs.KEEP
    player = Player(tmp_path / "songs")
    player.follower.playing("", "")
    for song in short:  # someone skips from song to song, and no player says which it is
        player.play(_again(song)[: round(3 * RATE)])
    assert len(player.reads) == songs.READS
    # turning it off and on doesn't get around that
    player.follower = Follower(player.library, player._read, player._save)
    player.play(_again(short[0])[: round(3 * RATE)])
    assert len(player.reads) == songs.READS


def test_a_steady_tone_is_cheap_to_look_up(monkeypatch):
    assert len(songs.nearby(np.full(songs.FIND, 7, np.uint32))[0]) == 33  # one word, and one for each bit
    monkeypatch.setattr(songs, "COMMON", 4)
    monkeypatch.setattr(songs, "MOST", 5)
    keys = np.array([1] * 5 + [2] * 4 + [3] * 3 + [4] * 2, np.uint32)
    which, places = songs._look_up(keys, np.array([1, 2, 3, 4], np.uint32))
    assert (which.tolist(), places.tolist()) == ([2, 2, 2, 3, 3], [9, 10, 11, 12, 13])  # the rarest
    monkeypatch.setattr(songs, "MOST", 20)
    which, places = songs._look_up(keys, np.array([1, 2], np.uint32))
    assert (which.tolist(), places.tolist()) == ([1] * 4, [5, 6, 7, 8])  # 1 is too common all the same


@pytest.mark.parametrize("pause", [True, False])  # False: the session ends with the song
@pytest.mark.parametrize(
    "heard",
    [
        [(0, 40)],  # skipped early
        [(50, 90)],  # heard from the middle
        [(0, 31), (55, 90)],  # both, which leaves a hole
        [(0, 82)],  # only the last 8 s are missing
        [(51, 90)],  # the same as from the middle, but half a step later
    ],
)
def test_a_song_heard_in_part_is_completed_by_the_next_play(tmp_path, music, heard, pause):
    whole = np.concatenate(music[:2])
    for k, (begin, end) in enumerate(heard):
        player = Player(tmp_path / f"songs{k}")
        player.play(whole[round(begin * RATE) : round(end * RATE)], title="Long")
        player.stop()
    for path in (tmp_path / "songs1").glob("*"):  # saved apart, as two sessions would
        path.rename(tmp_path / "songs0" / path.name)
    player = Player(tmp_path / "songs0")
    assert len(player.library.songs) == len(heard)
    places = player.play(_again(whole), _quiet(2 * pause), title="Long")
    player.stop()
    for begin, end in heard:
        known = [(k, place[1]) for k, place in enumerate(places) if place]
        known = [(k, place) for k, place in known if _at(begin) <= k < _at(end - 2)]
        assert len(known) > _at(end - begin - 4) and known[-1][0] - known[0][0] == len(known) - 1
        # also while it is joined to what came before; 2 k + 1 is the newest block
        assert all(abs(place - (2 * k + 1)) <= 3 for k, place in known)
    for moment in (20, 45, 70):  # live where nothing was saved
        assert (places[_at(moment)] is not None) == any(begin < moment < end for begin, end in heard)
    (song,) = player.library.songs.values()
    assert abs(song.blocks - len(whole)) <= 3
    words = read_song(song.path).words
    for begin, end in heard:  # everything is where it belongs; the last 6 s may be the newer recording
        part = slice(2 * _at(begin + 2), 2 * _at(end - 6), 2)
        assert any(  # one block may be missing where they meet
            np.array_equal(words[part], whole["word"][late:][part]) for late in (0, 1)
        )
    assert list((tmp_path / "songs0").iterdir()) == [song.path]

    player = Player(tmp_path / "songs0")
    places = player.play(_again(whole), _quiet(2), title="Long")
    assert None not in places[_at(2) : _at(88)]
    assert len(player.reads) == 1
    assert list((tmp_path / "songs0").iterdir()) == [song.path]


def test_a_song_is_not_written_again_for_a_few_seconds(tmp_path, music):
    player = Player(tmp_path / "songs")
    player.play(music[0][: round(42 * RATE)], title="One")
    player.stop()
    player.play(_again(music[0]), _quiet(2), title="One")
    (song,) = player.library.songs.values()
    assert song.seconds < 43


@pytest.mark.parametrize("start", [1, 1.5, 2])
def test_a_jump_into_the_beginning_of_a_song_is_not_taken_for_its_continuation(learned, music, start):
    player = Player(learned)
    before = {path: path.read_bytes() for path in learned.iterdir()}
    player.play(_song(7, 10), _again(music[0])[round(start * RATE) :], _quiet(2), title="One")
    player.stop()
    assert {path: path.read_bytes() for path in learned.iterdir()} == before


@pytest.mark.parametrize("jump", [True, False])
def test_a_jump_past_a_silent_beginning_is_noticed_too(tmp_path, music, jump):
    song = music[0].copy()
    song["level"][:45] = 0
    (tmp_path / "songs").mkdir()
    saved = write_song(tmp_path / "songs", Piece("One", "Band", song))
    player = Player(tmp_path / "songs")
    player.play(_song(7, 10), _again(song)[45 if jump else 0 :], _quiet(2), title="One")
    player.stop()
    (now,) = player.library.songs.values()
    assert (now.blocks == saved.blocks) == jump


def test_another_song_is_not_added_to_the_one_before_it(learned, music):
    player = Player(learned)
    player.play(_again(music[0]), title="One")
    player.play(_song(7, 20), _quiet(2), title="Other")  # without a pause, and too short to be saved
    player.play(_again(music[0]), _song(8, 35), _quiet(2))  # no title: it may be anything
    assert sorted(round(song.seconds) for song in player.library.songs.values()) == [45, 45]


def _export(library: Library) -> bytes:
    export = Export()
    return b"".join([*map(export.add, library.songs.values()), export.close()])


def _import(path, directory, room: int = 10**9):
    library = Library.load(directory) if directory.exists() else Library()
    return import_songs(path, directory, library.index, library.songs, room)


def test_exported_songs_can_be_imported_elsewhere(tmp_path, learned, music):
    library = Library.load(learned)
    first = next(song for song in library.songs.values() if song.title == "One")
    first.used = 1_700_000_000
    file, other = tmp_path / "songs.zip", tmp_path / "other"
    file.write_bytes(_export(library))
    result = _import(file, other)
    assert (len(result.songs), result.known, result.no_room, result.damaged) == (2, 0, 0, 0)
    copy = min(Library.load(other).songs.values(), key=lambda song: song.used)
    assert (copy.title, copy.artist, copy.used) == ("One", "Band", first.used)
    assert copy.path.read_bytes() == first.path.read_bytes()
    assert None not in Player(other).play(_again(music[1]), title="")[_at(2) : _at(42)]

    again = _import(file, other)
    assert (len(again.songs), again.known) == (0, 2)
    assert len(list(other.iterdir())) == 2


def test_importing_adds_only_songs_that_are_new(tmp_path, learned, music):
    friend = Player(tmp_path / "friend")
    friend.follower.save_untitled = True
    friend.play(_again(music[0])[1:], _quiet(2), title="ONE")  # recorded half a step later than here
    friend.play(_again(music[1])[100:], _quiet(2))  # a part of "Two", without a title
    friend.play(music[2][: round(38 * RATE)], _quiet(2), title="One")  # another song with that title
    file = tmp_path / "songs.zip"
    file.write_bytes(_export(friend.library))
    result = _import(file, learned)
    assert (len(result.songs), result.known) == (1, 2)
    ((song, _),) = result.songs
    assert np.array_equal(read_song(song.path).words[::2], music[2]["word"][: song.blocks : 2])


def test_an_import_reads_few_songs_with_the_same_title(tmp_path, music, monkeypatch):
    directory = tmp_path / "songs"
    for start in range(0, 600, 20):
        write_song(directory, Piece("Same", "", music[0][start : start + 1450]))
    other = write_song(tmp_path, Piece("Same", "", music[1][:1800])).path.read_bytes()
    reads = []
    monkeypatch.setattr(songs, "read_song", lambda path: reads.append(path) or read_song(path))
    assert len(_import(_zip(tmp_path / "songs.zip", other), directory).songs) == 1
    assert len(reads) == songs._VERSIONS


def test_four_fifths_of_what_sounds_have_to_match(music):
    copy = music[0].copy()
    copy["word"][1::2] = 0  # as on disk
    copy["level"][:, 3] = 0
    starts = np.linspace(0, len(copy) - songs.FIND - songs.MIN_LEFT, 10).astype(int)
    for start in starts[:5]:
        copy["level"][start : start + songs.FIND, 3] = SOUND
    for k, same in ((4, True), (3, False)):
        part = slice(starts[k], starts[k] + songs.FIND)
        copy["word"][part] = music[1]["word"][part]
        assert songs._covers(Piece(blocks=music[0]), Piece(blocks=copy)) == same
    copy["level"][:, 3] = 0
    assert not songs._covers(Piece(blocks=music[0]), Piece(blocks=copy))


def _zip(path, *files: bytes):
    with zipfile.ZipFile(path, "w") as zipped:
        for k, data in enumerate(files):
            zipped.writestr(f"{k}.song", data)
    return path


def test_a_song_that_is_in_the_file_twice_is_imported_once(tmp_path, learned):
    data = next(learned.glob("*.song")).read_bytes()
    result = _import(_zip(tmp_path / "songs.zip", data, data), tmp_path / "other")
    assert (len(result.songs), result.known) == (1, 1)
    assert len(list((tmp_path / "other").iterdir())) == 1


def test_a_song_that_fits_is_imported_after_one_that_does_not(tmp_path, music):
    files = [
        write_song(tmp_path, Piece(title, "", music[0][:length])).path.read_bytes()
        for title, length in (("Long", 2000), ("Short", 1500))
    ]
    result = _import(_zip(tmp_path / "songs.zip", *files), tmp_path / "other", room=1500)
    assert ([song.title for song, _ in result.songs], result.no_room) == (["Short"], 1)


def test_importing_skips_songs_when_there_is_no_room(tmp_path, learned, monkeypatch):
    file = tmp_path / "songs.zip"
    file.write_bytes(_export(Library.load(learned)))
    result = _import(file, tmp_path / "other", room=round(50 * RATE))
    assert (len(result.songs), result.no_room) == (1, 1)
    monkeypatch.setattr(songs.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 1000}))
    result = _import(file, tmp_path / "full")
    assert (len(result.songs), result.no_room) == (0, 2)


def test_an_import_can_hold_anything(tmp_path, learned, monkeypatch):
    good = next(learned.glob("*.song")).read_bytes()
    head = songs._HEAD.size
    magic, blocks, length, packed = songs._HEAD.unpack(good[:head])
    bomb = songs.zlib.compress(bytes(50_000_000))
    names = b'{"title": "../../up\\u0000\\n\\u202e", "artist": "' + b"x" * 1000 + b'"}'
    loud = songs.zlib.compress(b"\xff" * 4 * blocks)
    words, steps = good[head + length : len(good) - packed], good[len(good) - packed :]

    def file(details=names, levels=steps, blocks=blocks, words=words):
        return songs._HEAD.pack(magic, blocks, len(details), len(levels)) + details + words + levels

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("../../outside.song", file())
        for bad in (
            b"",
            b"nonsense",
            good[:-1],
            good[: len(good) // 2],
            good + b"x",
            file(blocks=blocks + 400),
            file(blocks=0),
            file(blocks=2**32 - 1),
            file(levels=b"nonsense"),
            file(details=b"[]"),
            file(details=b"{}"),
            file(details=b"[" * 4000),
            file(details=b"x" * 5000),
            bytes(100_000_000),
        ):
            zipped.writestr("bad", bad)
        zipped.writestr("another way to compress", good, zipfile.ZIP_LZMA)
        zipped.writestr("no checksum", file(b'{"title": "C", "artist": ""}', steps[:-4]))
        zipped.writestr("levels that unpack to 50 MB", file(b'{"title": "A", "artist": ""}', bomb))
        zipped.writestr(
            "levels that are too high", file(b'{"title": "B", "artist": ""}', loud, words=words[::-1])
        )
    path = tmp_path / "songs.zip"
    path.write_bytes(out.getvalue())
    unpacked, read = [], zipfile.ZipFile.read
    monkeypatch.setattr(
        zipfile.ZipFile, "read", lambda self, info: unpacked.append(info.file_size) or read(self, info)
    )
    result = _import(path, tmp_path / "a" / "b")
    assert max(unpacked) < 1_000_000
    assert [song.title for song, _ in result.songs] == ["../../up", "B"]
    assert read_song(result.songs[1][0].path).levels[0].tolist() == [255, 255, 255, 255]
    assert result.damaged == 17
    first = result.songs[0][0]
    assert (first.title, len(first.artist)) == ("../../up", 200)
    assert len(list((tmp_path / "a" / "b").iterdir())) == len(result.songs)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a", "songs", "songs.zip"]
    for song, _ in result.songs:
        assert read_song(song.path).n == blocks


def test_what_is_not_an_export_is_not_even_opened(tmp_path, learned, monkeypatch):
    path = tmp_path / "songs.zip"
    good = _export(Library.load(learned))
    path.write_bytes(good)
    assert len(_import(path, tmp_path / "other").songs) == 2
    monkeypatch.setattr(songs.zipfile, "ZipFile", None)
    end = len(good) - 22
    for bad in (
        b"",
        b"PK",
        good[:-1],
        next(learned.glob("*.song")).read_bytes(),
        good[: end + 10] + b"\xff\xff" + good[end + 12 :],  # 65,535 files
        good[: end + 12] + b"\xff\xff\xff\x05" + good[end + 16 :],  # a list of 100 MB
        good[:end] + b"PK\x06\x07" + bytes(16) + good[end:],  # the other kind of list, without limits
    ):
        path.write_bytes(bad)
        with pytest.raises(zipfile.BadZipFile):
            _import(path, tmp_path / "other")
