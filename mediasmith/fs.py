"""Cached directory listings — the NAS-performance layer.

Two rules (measured in v1 against the SMB library — 7.7s vs 0.01s for a
3,000-entry folder):

1. List with ``os.scandir`` and use the DirEntry's own type information;
   never issue one ``stat`` per entry.
2. Cache listings for the life of the process, keyed by the directory's
   mtime signature. A revisit costs one ``stat``; any change to the
   directory's contents changes its signature, so staleness is impossible.

``CachedPath`` closes the loop for widgets that call ``Path.is_dir()`` per
entry (Textual's DirectoryTree does, twice): it answers from the listing
instead of the filesystem.

Third rule, added 2026-08-22 after Nick froze the app navigating to
``/Volumes/Room of Requirement/VIDEO/Sort/``:

3. **Nothing here is safe to call on the event loop.** A cache HIT still
   costs the signature ``stat``, and against a spun-down SMB disk that
   one stat blocks for seconds — long enough that the whole TUI stops
   redrawing and stops taking keys. The ``a``-prefixed wrappers below
   (``alist_dir``, ``acached_children``, ``ais_dir``, ``anode_type``) are the
   async front door: every widget on the event loop uses those, and the
   plain functions are for thread workers only.

Fourth rule, added 2026-11-16 after measuring a cold listing of the
3,029-entry Music Library at 13.6s (warm: 7ms; its ``stat``: ~0ms):

4. **The listing cache outlives the process.** ``save_snapshot`` writes
   it to local disk at quit and ``load_snapshot`` reads it back at
   launch. Nothing about rule 2 changes: every saved listing is still
   checked against its directory's signature before it is used, so an
   unchanged folder costs one ``stat`` on the next launch and a changed
   or deleted one is re-listed (or fails) exactly as a cache miss would.
   The snapshot is never shown unverified.

Fifth rule, same day — **the tree's listings go first.** Every reader of
the share takes a turn by priority (``FOREGROUND`` < ``DETAILS`` <
``NEAR`` < ``TOTALS`` < ``DEEP``): a background reader holds a ``claim``
on its level for as long as it has work, and waits its ``turn`` before
each directory while any higher level holds one. Two readers of the same
directory share one listing (``list_dir`` is single-flight), so the
details pane counting a folder never doubles the tree's wait to open it.
The prefetcher (prefetch.py) is NEAR and DEEP; ``tree_totals`` is TOTALS;
the details pane's folder reads are DETAILS.

Sixth rule, 2026-11-28 (Nick: browsing must never wait on details) —
**a turn is taken between ENTRIES, not only between directories.** A
cold 3,032-entry listing is 13.4s on the share, and the server answers
one client's requests largely in turn, so a background reader that has
already started a big directory used to keep the wire for its whole
length while the tree waited behind it. Background listings and the size
walk now stop mid-directory whenever a more urgent level holds a claim,
and resume once it lets go. A listing someone more urgent is waiting ON
(single-flight) is promoted to that reader's level instead, so the two
never wait on each other.

Seventh rule, 2026-11-29 — **nothing outside this module lists a folder
itself.** Every listing goes through ``list_dir`` / ``list_dir_behind``
/ ``walk``, so it is cached, single-flight, and takes its turn. Six pane
probes each re-reading the 3,031-entry Music Library on their own is
what kept the tree waiting after rules 5 and 6 were in;
``test_nothing_lists_the_share_around_fs`` keeps it from coming back.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR

_cache: dict[str, tuple[tuple[int, int, int], tuple["Entry", ...]]] = {}
_totals: dict[str, tuple[tuple[int, int, int], "Totals"]] = {}

SNAPSHOT_LIMIT = 20000
"""Directories kept in the saved snapshot — the most recently used."""

_digit_runs = re.compile(r"(\d+)")


def sort_key(name: str) -> tuple:
    """Finder-style ordering: case-insensitive, digit runs compare as numbers
    ("2 Song" before "10 Song"), files and folders interleaved.

    Splitting on a captured digit run alternates text/digit chunks starting
    with text, so same-index chunks always share a type and tuples compare.
    """
    return tuple(int(chunk) if chunk.isdigit() else chunk.lower()
                 for chunk in _digit_runs.split(name))


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    is_dir: bool
    is_link: bool = False
    """A symlink (DirEntry type info, free). Recursive walks never descend
    one: a link back up the tree would never finish."""


FOREGROUND, DETAILS, NEAR, TOTALS, DEEP = range(5)
"""Reader priorities, most urgent first (rule 5)."""

_turns = threading.Condition()
_claims = [0, 0, 0, 0, 0]


class _Flight:
    """One directory being listed: who is listing it, at what priority."""

    __slots__ = ("done", "level")

    def __init__(self, level: int) -> None:
        self.done = threading.Event()
        self.level = level


_inflight: dict[str, _Flight] = {}


@contextmanager
def claim(level: int):
    """Hold ``level`` for the duration: every lower-priority reader waits."""
    with _turns:
        _claims[level] += 1
    try:
        yield
    finally:
        with _turns:
            _claims[level] -= 1
            _turns.notify_all()


def turn(level: int, should_stop=None, poll: float = 0.1) -> float:
    """Wait until no MORE urgent level holds a claim; seconds waited.

    Returns early (still counting) once ``should_stop()`` is true, so a
    reader whose reason to run has gone away is never parked forever.
    """
    start = time.monotonic()
    with _turns:
        while any(_claims[:level]):
            if should_stop is not None and should_stop():
                break
            _turns.wait(poll)
    return time.monotonic() - start


def outranked(level: int) -> bool:
    """True while a MORE urgent level holds a claim (rule 6's hint).

    Read without the lock: it is asked once per entry, and a stale answer
    costs one entry's worth of waiting, never a wrong result.
    """
    return any(_claims[:level])


def clear_cache() -> None:
    _cache.clear()
    _totals.clear()


def _signature(path: Path) -> tuple[int, int, int]:
    """The mtime signature every cache here is keyed by. Raises OSError."""
    st = path.stat()
    return (st.st_mtime_ns, st.st_ino, st.st_nlink)


def list_dir(path: Path | str, level: int = FOREGROUND) -> tuple[Entry, ...]:
    """Entries of ``path`` in ``sort_key`` order. Raises OSError.

    ``level`` is the caller's priority (rule 5). A background caller
    should already be holding a ``claim`` and have waited its ``turn``;
    a foreground one claims here, so background readers yield to it.
    """
    if level != FOREGROUND:
        return _list_dir(Path(path), level)
    with claim(FOREGROUND):
        return _list_dir(Path(path), level)


@contextmanager
def behind(level: int, should_stop=None):
    """Hold ``level`` and wait its ``turn``, for a reader of FILES — tags,
    covers, headers (rule 5 for everything the pane reads, 2026-11-29).
    A file read is one short trip, so it waits before, not during."""
    with claim(level):
        turn(level, should_stop)
        yield


def list_dir_fresh(path: Path | str) -> tuple[Entry, ...]:
    """``list_dir`` that never trusts the cache: for the spelling checks
    in casing.py, where a case-only rename on SMB may leave the folder's
    mtime — the signature — unchanged. The fresh answer is cached."""
    _cache.pop(str(Path(path)), None)
    return list_dir(path)


def list_dir_behind(path: Path | str, level: int,
                    should_stop=None) -> tuple[Entry, ...]:
    """``list_dir`` for a one-off background reader: claim ``level``,
    wait its ``turn``, then list. Raises OSError."""
    with claim(level):
        turn(level, should_stop)
        return list_dir(path, level=level)


def _list_dir(path: Path, level: int) -> tuple[Entry, ...]:
    key = str(path)
    while True:             # single-flight: one scandir per directory
        with _turns:
            running = _inflight.get(key)
            if running is None:
                mine = _inflight[key] = _Flight(level)
                break
            if level < running.level:
                # promote it: a listing paused for OUR claim (rule 6)
                # would otherwise wait on us while we wait on it
                running.level = level
                _turns.notify_all()
        running.done.wait()  # then re-check: its answer is usually cached
    try:
        return _read_listing(path, key)
    finally:
        with _turns:
            del _inflight[key]
        mine.done.set()


def _yield_to_urgent(key: str) -> None:
    """Rule 6: a background listing steps aside, mid-directory, while a
    more urgent level holds a claim — unless it has been promoted."""
    flight = _inflight.get(key)
    if flight is None or not outranked(flight.level):
        return
    with _turns:
        while outranked(flight.level):
            _turns.wait(0.1)


def _read_listing(path: Path, key: str) -> tuple[Entry, ...]:
    sig = _signature(path)
    hit = _cache.get(key)
    if hit is not None and hit[0] == sig:
        _cache[key] = _cache.pop(key, hit)   # most recently used last
        return hit[1]

    found: list[os.DirEntry] = []
    with os.scandir(path) as it:
        # iterating is what fetches the next batch from the server, so
        # stopping between entries is what hands the wire over (rule 6)
        for e in it:
            _yield_to_urgent(key)
            found.append(e)
    entries: list[Entry] = []
    for e in sorted(found, key=lambda e: sort_key(e.name)):
        try:
            is_dir = e.is_dir()   # DirEntry type info — no stat round trip
            is_link = e.is_symlink()
        except OSError:
            is_dir = is_link = False
        entries.append(Entry(e.name, is_dir, is_link))
    result = tuple(entries)
    _cache[key] = (sig, result)
    return result


def snapshot_path() -> Path:
    """Where the saved listings live — local disk, XDG if asked."""
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "mediasmith" / "listings.json"


def load_snapshot(path: Path | None = None) -> None:
    """Seed the listing cache from the last session (rule 4).

    Anything unreadable leaves the cache as it was: a missing or broken
    snapshot costs a cold listing, never an error.
    """
    path = path or snapshot_path()
    try:
        stored = json.loads(path.read_text())
        dirs = stored["dirs"]
        # [name, is_dir] before 2026-11-29, [name, is_dir, is_link] since
        loaded = {key: (tuple(sig), tuple(Entry(e[0], bool(e[1]),
                                                bool(e[2]) if len(e) > 2
                                                else False)
                                          for e in entries))
                  for key, (sig, entries) in dirs.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return
    for key, value in loaded.items():
        _cache.setdefault(key, value)


def save_snapshot(path: Path | None = None) -> None:
    """Write the listing cache to local disk (rule 4). Thread-only.

    Through a temporary file and a rename, like prefs; failure is silent.
    """
    path = path or snapshot_path()
    recent = list(dict(_cache).items())[-SNAPSHOT_LIMIT:]
    dirs = {key: [list(sig), [[e.name, int(e.is_dir), int(e.is_link)]
                              for e in entries]]
            for key, (sig, entries) in recent}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.new")
        temporary.write_text(json.dumps({"version": 1, "dirs": dirs}))
        temporary.replace(path)
    except OSError:
        pass


def walk(root: Path | str, level: int = FOREGROUND):
    """``os.walk`` over the listing cache: ``(folder, entries)`` top-down,
    folders in ``sort_key`` order, dot-folders and symlinked folders never
    entered. An unreadable folder is skipped, never raised. Thread-only.

    The ONLY recursive lister outside this module's own size walk — the
    test suite fails if a module lists the share any other way (rule 7).
    """
    stack = [Path(root)]
    while stack:
        folder = stack.pop()
        try:
            entries = (list_dir(folder) if level == FOREGROUND
                       else list_dir_behind(folder, level))
        except OSError:
            continue
        yield folder, entries
        stack.extend(reversed([folder / e.name for e in entries
                               if e.is_dir and not e.is_link
                               and not e.name.startswith(".")]))


class CachedPath(Path):
    """A Path whose ``is_dir()`` answers from the listing, not the disk."""

    _ms_is_dir: bool

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._ms_is_dir


async def alist_dir(path: Path | str) -> tuple[Entry, ...]:
    """``list_dir`` off the event loop. Raises OSError."""
    return await asyncio.to_thread(list_dir, path)


def cached_children(path: Path | str) -> list[CachedPath]:
    """Children of ``path`` as CachedPaths; empty list if unreadable."""
    path = Path(path)
    try:
        entries = list_dir(path)
    except OSError:
        return []
    children = []
    for entry in entries:
        child = CachedPath(path / entry.name)
        child._ms_is_dir = entry.is_dir
        children.append(child)
    return children


async def acached_children(path: Path | str) -> list[CachedPath]:
    """``cached_children`` off the event loop."""
    return await asyncio.to_thread(cached_children, path)


async def ais_dir(path: Path) -> bool:
    """``path.is_dir()`` without blocking the event loop.

    A CachedPath already knows — no syscall and no thread hop; anything
    else pays for a stat, which is the call that hangs on a sleeping NAS.
    """
    if isinstance(path, CachedPath):
        return path.is_dir()
    return await asyncio.to_thread(_safe_is_dir, path)


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


async def anode_type(path: Path | str) -> str:
    """``"dir"`` | ``"file"`` | ``"missing"`` — one off-thread stat.

    One syscall answers what ``is_dir()`` then ``is_file()`` asked in two;
    on the NAS each of those is a network round trip.
    """
    return await asyncio.to_thread(node_type, path)


def node_type(path: Path | str) -> str:
    try:
        st = os.stat(path)
    except OSError:
        return "missing"
    return "dir" if S_ISDIR(st.st_mode) else "file"


# -- recursive totals: how many files, how many bytes (Nick, todo-5) ----------


@dataclass(frozen=True, slots=True)
class Totals:
    files: int
    bytes: int
    complete: bool = True
    """False when the budget ran out: the numbers are a floor, not a sum."""


TOTALS_BUDGET_SECONDS = 8.0
"""How long a walk may run before it reports what it has. Sizes cost one
stat PER FILE — the exact thing rule 1 avoids elsewhere, and unavoidable
here — so a season folder is instant and VIDEO/ entire is not. A budget
keeps the worker (and the share) from grinding for minutes on a number
nobody is waiting for; the pane prints the floor with a "+"."""

_CLOCK_EVERY = 256      # files between clock reads (time.monotonic is cheap,
                        # but not 50,000-times-per-directory cheap)


def tree_totals(path: Path | str,
                budget: float = TOTALS_BUDGET_SECONDS,
                should_stop=None) -> Totals:
    """Count the files under ``path`` and add up their bytes, recursively.

    Thread-only, like everything here — and slower than its neighbors by
    a wide margin, so the details pane fills it in late.

    Cached against the folder's OWN signature, which catches every change
    to its direct children (what mediasmith's own actions make) but not
    one buried three levels down; ``^r`` drops the cache. Dot entries are
    skipped, matching the ``contains`` counts. Symlinked directories are
    counted, never descended — a loop would never finish.

    An unreadable subfolder contributes nothing rather than raising: a
    permission-denied corner should cost accuracy, not the whole number.
    Raises OSError only when ``path`` itself cannot be stat'ed.

    ``should_stop`` is asked as often as the clock is: a thread worker
    cannot be interrupted, so a walk whose selection has moved on has to
    give up from the inside — otherwise arrowing down a list of folders
    leaves one live walk per row, all of them on the same share.
    """
    path = Path(path)
    sig = _signature(path)
    key = str(path)
    hit = _totals.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]

    with claim(TOTALS):
        return _walk_totals(path, key, sig, budget, should_stop)


def _walk_totals(path, key, sig, budget, should_stop) -> Totals:
    deadline = time.monotonic() + budget
    files = total = seen = 0
    complete = True
    stack = [path]

    def out_of_road() -> bool:
        return (time.monotonic() > deadline
                or (should_stop is not None and should_stop()))

    while stack and complete:
        current = stack.pop()
        # the tree's listings go first (rule 5); time spent waiting for
        # them is not time spent walking, so it does not eat the budget
        deadline += turn(TOTALS, should_stop)
        if out_of_road():           # …between directories, and every
            complete = False        # _CLOCK_EVERY entries within one
            break
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if outranked(TOTALS):       # rule 6: step aside mid-
                        deadline += turn(TOTALS, should_stop)  # directory
                    if entry.name.startswith("."):
                        continue
                    seen += 1
                    if not seen % _CLOCK_EVERY and out_of_road():
                        complete = False
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        files += 1
                        total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    result = Totals(files=files, bytes=total, complete=complete)
    if complete:            # a floor is not worth remembering
        _totals[key] = (sig, result)
    return result
