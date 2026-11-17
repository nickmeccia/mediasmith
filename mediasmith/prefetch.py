"""List the folders below the cursor before anyone asks for them.

Nick, 2026-11-16: landing on ``AUDIO/`` should start listing ``Inbox``,
``iTunes`` and ``Music Library`` behind the scenes, then THEIR folders,
so that → on any of them opens a listing that is already in the cache.
Moving the cursor restarts the crawl from the new row.

Shape of a crawl, from the row the cursor rests on (a folder, or a
file's folder):

- the folder itself, then its subfolders in tree order — ``fs.NEAR``,
  ahead of the details pane's size walk;
- then every folder one level further down — ``fs.DEEP``, behind it;
- then nothing. Two levels is the whole reach (Nick's answer), and the
  crawl STOPS once nobody has pressed a key for ``IDLE_SECONDS``: it
  exists to save waiting while someone is browsing, not to keep the
  NAS's disks spinning while mediasmith sits in a background tab.

Everything lands in ``fs``'s listing cache, so it is verified before use
like any other listing and it rides the snapshot into the next launch.

IO lives on ONE daemon thread; the event loop only calls ``aim`` and
``touch``, which set a few fields and return. ``enable`` is called by
``app.main`` alone, so the test suite's trees never crawl.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from . import fs

__all__ = ["enable", "aim", "touch", "DEPTH", "IDLE_SECONDS"]

DEPTH = 2
"""Levels of folders listed below the crawl's start."""

IDLE_SECONDS = 120.0
"""No key for this long and the crawl stops until the next one."""

SETTLE_SECONDS = 0.15
"""The cursor must rest this long before a crawl starts (details'
debounce): arrowing down a column restarts nothing per row."""


class _Crawler:
    def __init__(self) -> None:
        self._wake = threading.Condition()
        self._start: Path | None = None
        self._generation = 0
        self._aimed_at = 0.0
        self._last_key = time.monotonic()
        self._thread: threading.Thread | None = None

    # -- event-loop side: no IO, no waiting ------------------------------

    def enable(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="mediasmith-prefetch")
            self._thread.start()

    def aim(self, start: Path) -> None:
        with self._wake:
            self._start = start
            self._generation += 1
            self._aimed_at = self._last_key = time.monotonic()
            self._wake.notify_all()

    def touch(self) -> None:
        with self._wake:
            idle = self._idle()
            self._last_key = time.monotonic()
            if idle:
                self._wake.notify_all()     # resume a crawl that went idle

    # -- crawl thread ------------------------------------------------------

    def _idle(self) -> bool:
        return time.monotonic() - self._last_key > IDLE_SECONDS

    def _stale(self, generation: int) -> bool:
        return generation != self._generation or self._idle()

    def _run(self) -> None:
        done = None             # (start, generation) of the last full crawl
        while True:
            with self._wake:
                while (self._start is None or self._idle()
                       or done == (self._start, self._generation)):
                    self._wake.wait(1.0)
                start, generation = self._start, self._generation
                settle = self._aimed_at + SETTLE_SECONDS - time.monotonic()
            if settle > 0:
                time.sleep(settle)
                if generation != self._generation:
                    continue
            if self._crawl(start, generation):
                done = (start, generation)

    def _crawl(self, start: Path, generation: int) -> bool:
        """Breadth-first to DEPTH; True if it ran to the end."""
        level = [start]
        for depth in range(DEPTH + 1):
            priority = fs.NEAR if depth <= 1 else fs.DEEP
            below: list[Path] = []
            with fs.claim(priority):
                for folder in level:
                    fs.turn(priority, lambda: self._stale(generation))
                    if self._stale(generation):
                        return False
                    try:
                        entries = fs.list_dir(folder, level=priority)
                    except OSError:
                        continue
                    below.extend(folder / e.name for e in entries
                                 if e.is_dir and not e.name.startswith("."))
            level = below
            if not level:
                break
        return True


_crawler = _Crawler()
enable = _crawler.enable
aim = _crawler.aim
touch = _crawler.touch
