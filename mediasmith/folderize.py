"""Folderize engine: organize audio files into Artist/Album folders.

Evaluated against mediasmith-v1 ``tools/audiosmith/folderize`` rather
than ported: v1's directory resolver refused to reuse a directory that
already existed, so re-running it on an organized library would have
rebuilt everything into ``Artist (1)/``. v2 reuses existing folders and
treats a file already sitting at ``…/Artist/Album/`` (by its own tags)
as in place — which is also what lets the UI show the folderize button
only when there is actually something to do.

Pure logic + filesystem moves; no widgets, no printing. Plans are
data; the pane renders them.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import fs, kinds
from .text import sanitize_component as sanitize

SKIPPED_DIR_NAME = "* Skipped"

PROBE_BUDGET = 200
"""How many tag reads a background probe may spend before assuming an
unscanned subtree is organized (false negatives beat NAS meltdowns)."""


@dataclass(frozen=True)
class Move:
    source: Path
    target: Path


@dataclass(frozen=True)
class Skip:
    source: Path
    reason: str


@dataclass(frozen=True)
class FolderizePlan:
    root: Path
    moves: list[Move] = field(default_factory=list)
    skips: list[Skip] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.moves and not self.skips

    def structure(self) -> dict[str, dict[str, int]]:
        """{artist: {album: file count}} for rendering the preview."""
        out: dict[str, dict[str, int]] = {}
        for move in self.moves:
            album_dir = move.target.parent
            artist = album_dir.parent.name
            out.setdefault(artist, {})
            out[artist][album_dir.name] = out[artist].get(album_dir.name,
                                                          0) + 1
        return out


def read_tags(path: Path) -> dict[str, str]:
    """artist/album (first values, stripped) — empty dict if unreadable."""
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(str(path), easy=True)
    except Exception:
        return {}
    if audio is None or audio.tags is None:
        return {}

    def first(key: str) -> str:
        values = audio.tags.get(key, [])
        return str(values[0]).strip() if values else ""

    return {name: value
            for name in ("artist", "album") if (value := first(name))}


def iter_audio(root: Path, max_dirs: int | None = None,
               level: int = fs.FOREGROUND):
    """Lazily yield audio files under ``root``, hidden and symlinked dirs
    skipped. ``max_dirs`` bounds the walk (probes must not crawl a whole
    NAS).

    Every folder comes from fs's listing cache (fs rule 7), so a walk
    shares the listings the tree and the prefetcher already made. A
    background ``level`` (the button probes) also waits its turn before
    each file the caller reads: each tag read is a trip to the share."""
    for visited, (folder, entries) in enumerate(fs.walk(root, level), 1):
        if max_dirs is not None and visited > max_dirs:
            return
        for entry in entries:
            if (not entry.is_dir and not entry.name.startswith(".")
                    and Path(entry.name).suffix.lower()
                    in kinds.AUDIO_EXTENSIONS):
                if level != fs.FOREGROUND:
                    fs.turn(level)
                yield folder / entry.name


def find_audio(root: Path) -> list[Path]:
    """Every audio file under ``root``, sorted."""
    return sorted(iter_audio(root))


def _placement(file: Path, tags: dict[str, str],
               root: Path) -> tuple[str, Path | str]:
    """Classify one file: ("ok", target) | ("organized", "") |
    ("skip", reason)."""
    artist = tags.get("artist", "")
    album = tags.get("album", "")
    if not artist and not album:
        reason = "no artist or album tag"
    elif not artist:
        reason = "no artist tag"
    elif not album:
        reason = "no album tag"
    else:
        # already at <anything>/Artist/Album/file by its own tags: in
        # place, even when the highlighted root sits deeper or higher
        parent = file.parent
        if (parent.name == sanitize(album)
                and parent.parent.name == sanitize(artist)):
            return "organized", ""
        return "ok", root / sanitize(artist) / sanitize(album) / file.name
    if file.parent.name == SKIPPED_DIR_NAME:
        return "organized", ""      # already skipped: not actionable again
    return "skip", reason


def build_plan(root: Path) -> FolderizePlan:
    """The full folderize plan for ``root``. Reads tags of every audio
    file beneath it — run in a worker."""
    moves: list[Move] = []
    skips: list[Skip] = []
    claimed: set[Path] = set()
    for file in find_audio(root):
        state, result = _placement(file, read_tags(file), root)
        if state == "ok":
            target = _free_name(result, claimed, file)  # type: ignore[arg-type]
            claimed.add(target)
            moves.append(Move(file, target))
        elif state == "skip":
            skips.append(Skip(file, result))            # type: ignore[arg-type]
    return FolderizePlan(root=root, moves=moves, skips=skips)


def _free_name(target: Path, claimed: set[Path],
               source: Path | None = None) -> Path:
    """Dodge collisions with existing files and this plan's own targets
    ('name (1).ext', Chrome convention). Directories are reused.

    ``source`` is the file being placed: on a case-insensitive volume a
    file already sitting in ``the beatles/abbey road/`` collides with
    ITSELF at ``The Beatles/Abbey Road/``, and folderize used to answer
    that by renaming it "01 Song (1).mp3" — every run adding another
    number (Nick, 2026-08-25). A candidate that is the source file is not
    a collision.
    """
    candidate = target
    i = 1
    while candidate in claimed or (candidate.exists()
                                   and not _is_source(candidate, source)):
        candidate = target.with_name(f"{target.stem} ({i}){target.suffix}")
        i += 1
    return candidate


def _is_source(candidate: Path, source: Path | None) -> bool:
    if source is None:
        return False
    try:
        return os.path.samefile(candidate, source)
    except OSError:
        return False


def wanted_dirs(plan: FolderizePlan) -> list[Path]:
    """Every directory ``plan`` means to create or reuse — artist folders
    before their albums. The pane checks these for case-only collisions
    before executing (``casing.clashes``)."""
    out: list[Path] = []
    for move in plan.moves:
        album = move.target.parent
        out.append(album.parent)
        out.append(album)
    if plan.skips:
        out.append(plan.root / SKIPPED_DIR_NAME)
    return out


def probe(root: Path, budget: int = PROBE_BUDGET) -> bool:
    """Whether folderize has anything to do under ``root`` — the button
    test. Stops at the first actionable file; gives up (False) once the
    budget is spent, so an organized 3,000-file NAS tree costs a bounded
    number of tag reads."""
    spent = 0
    for file in iter_audio(root, max_dirs=max(budget, 50), level=fs.DETAILS):
        if spent >= budget:
            return False
        spent += 1
        state, _ = _placement(file, read_tags(file), root)
        if state in ("ok", "skip"):
            return True
    return False


def execute(plan: FolderizePlan) -> tuple[int, int, list[tuple[Path, str]]]:
    """Apply the plan: move files, park skips in ``* Skipped``, prune
    empty directories. Returns (moved, skipped, errors)."""
    errors: list[tuple[Path, str]] = []
    moved = 0
    for move in plan.moves:
        try:
            move.target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(move.source), str(move.target))
            moved += 1
        except Exception as error:
            errors.append((move.source, str(error)))

    skipped = 0
    if plan.skips:
        skip_dir = plan.root / SKIPPED_DIR_NAME
        try:
            skip_dir.mkdir(exist_ok=True)
        except OSError as error:
            errors.append((skip_dir, str(error)))
        else:
            claimed: set[Path] = set()
            for skip in plan.skips:
                if not skip.source.exists():
                    continue
                target = _free_name(skip_dir / skip.source.name, claimed)
                claimed.add(target)
                try:
                    shutil.move(str(skip.source), str(target))
                    skipped += 1
                except Exception as error:
                    errors.append((skip.source, str(error)))

    _prune_empty_dirs(plan.root)
    return moved, skipped, errors


def _prune_empty_dirs(root: Path) -> None:
    # every folder below root, deepest first (rmdir only takes empty ones)
    below = [folder for folder, _ in fs.walk(root) if folder != root]
    for folder in sorted(below, key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()      # only succeeds when empty
        except OSError:
            pass
