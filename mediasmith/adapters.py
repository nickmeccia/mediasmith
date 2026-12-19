"""Metadata adapters: filesystem in, plain dataclasses out — and back.

This is the engine/frontend seam. Nothing here knows about widgets;
everything returns data the UI can render or a later engine can consume,
and the write half takes plain field dicts back.
"""

from __future__ import annotations

import io
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from . import casing, container
from . import epub as epublib
from . import fs, kinds, posters

AUDIO_FIELDS = ['title', 'artist', 'albumartist', 'album', 'genre',
                'date', 'tracknumber', 'discnumber', 'composer']
BOOK_FIELDS = ['title', 'author', 'author sort', 'series', 'series number',
               'publisher', 'language', 'date']

# Display labels for fields whose internal key isn't what we want on screen.
# The keys stay as-is (audio keys double as mutagen tag names); only the
# rendered label differs. See EditForm.set_fields.
FIELD_LABELS = {'albumartist': 'album artist', 'tracknumber': 'track no.',
                'discnumber': 'disc no.', 'series number': 'series no.'}


@dataclass(frozen=True)
class AudioDetails:
    fields: dict[str, str]
    length_seconds: float
    size: int
    cover: bytes | None
    filetype: str = ""          # suffix name ("mp3"), as VideoDetails.container
    bitrate: int = 0            # bits per second; 0 when nothing reports one


@dataclass(frozen=True)
class VideoDetails:
    size: int
    container: str              # suffix name ("mkv") — free, no ffprobe
    subtitle_name: str | None
    poster_name: str | None
    poster_bytes: bytes | None


@dataclass(frozen=True)
class BookDetails:
    fields: dict[str, str]
    size: int
    cover: bytes | None


@dataclass(frozen=True)
class ImageDetails:
    size: int
    data: bytes
    width: int      # 0 when Pillow can't parse the file
    height: int


@dataclass(frozen=True)
class FolderDetails:
    counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class VectorDetails:
    size: int
    suffix: str
    """The canvas is NOT read here: an .ai's private data is ~½MB to
    inflate, and this read is on the event loop. DetailsView probes it in
    a worker and fills the rows in late."""


@dataclass(frozen=True)
class OtherDetails:
    size: int
    suffix: str


Details = (AudioDetails | VideoDetails | BookDetails | ImageDetails
           | FolderDetails | VectorDetails | OtherDetails)


def read_details(path: Path, kind: str | None = None) -> Details:
    """Read display metadata for ``path``. May raise OSError and friends.

    Pass ``kind`` when the caller has already classified the path
    (``resolve`` has) and the classifying stat goes with it.
    """
    return _READERS[kind or kinds.kind_of(path)](path)


# -- resolve: one answer per selection, cached --------------------------------


@dataclass(frozen=True)
class Resolved:
    """Everything the pane needs to show one selection, settled in a
    single pass: the kind, the album-like children a folder edits as, and
    the details themselves. One worker call, one cache entry — so a
    revisit, and a descent onto the file already on screen, cost nothing.
    """

    path: Path
    kind: str
    bulk: list[Path] | None = None
    """An album-like folder's writable children — the bulk form's input.
    When this is set, ``details`` is None: the bulk read is its own pass."""
    details: Details | None = None


# Keyed by path ALONE, never by an mtime signature: validating one is a
# stat, and a stat on a spun-down SMB disk is exactly the freeze rule 4
# forbids on the event loop (2026-08-22). The cache is ours to invalidate
# instead — every write that lands calls `forget`, and ^r refresh, which
# already drops the listing cache, drops this one with it.
#
# Bounded, because an entry carries cover and poster BYTES: 3,000 albums
# of half-megabyte art would be gigabytes. 64 is deep enough for the
# browsing this exists to make free — up and down one folder, and back to
# the file you just left.
# A lock, because the two sides live on different threads: `resolve` fills
# the cache from a worker while `peek` and `forget` read and clear it on the
# event loop. Without it, forget's sweep can iterate a dict the worker is
# writing — "mutated during iteration", mid-browse, which in a TUI reads as
# a silent death.
_CACHE_LIMIT = 64
_LOCK = threading.Lock()
_cache: "OrderedDict[Path, Resolved]" = OrderedDict()


def resolve(path: Path, is_dir: bool | None = None) -> Resolved:
    """``peek``'s cold path: read the selection and cache the answer.

    THREAD ONLY — it reads the filesystem. Pass ``is_dir`` when the
    caller already knows (the tree does, from its DirEntry), and the
    classifying stat goes away too.
    """
    hit = peek(path)
    if hit is not None:
        return hit
    # the read itself runs OUTSIDE the lock: it is the slow part, and two
    # selections reading different files must not queue behind each other
    kind = kinds.kind_of(path, is_dir=is_dir)
    if kind == kinds.FOLDER:
        resolved = Resolved(path, kind, bulk=bulk_paths_for_folder(path))
        if resolved.bulk is None:
            resolved = Resolved(path, kind, details=read_details(path, kind))
    else:
        resolved = Resolved(path, kind, details=read_details(path, kind))
    with _LOCK:
        _cache[path] = resolved
        while len(_cache) > _CACHE_LIMIT:
            _cache.popitem(last=False)
    return resolved


def peek(path: Path) -> Resolved | None:
    """The cached answer, or None. The ONLY read that is safe on the
    event loop, because it never touches the filesystem."""
    with _LOCK:
        hit = _cache.get(path)
        if hit is not None:
            _cache.move_to_end(path)
        return hit


def forget(path: Path | None = None) -> None:
    """Drop cached answers: ``path`` and anything cached beneath it, or
    everything when called bare. Every write that lands calls this — the
    cache has no other way to learn that a file changed."""
    with _LOCK:
        if path is None:
            _cache.clear()
            return
        for cached in [p for p in _cache
                       if p == path or path in p.parents]:
            del _cache[cached]


def _read_audio(path: Path) -> AudioDetails:
    from mutagen import File as MutagenFile
    audio = MutagenFile(str(path), easy=True)
    tags = (audio.tags or {}) if audio is not None else {}

    def joined(values) -> str:
        return "; ".join(str(v) for v in values)

    # The standard fields always show (empty when absent, so they can be
    # filled in); whatever else the file carries follows.
    fields = {name: joined(tags.get(name, [])) for name in AUDIO_FIELDS}
    for name in sorted(set(tags.keys()) - set(AUDIO_FIELDS)):
        fields[name] = joined(tags.get(name, []))
    info = getattr(audio, "info", None)
    length = float(getattr(info, "length", 0) or 0)
    size = path.stat().st_size
    # every mutagen info class carries .bitrate; a format that doesn't
    # still yields the average one the file's own bytes imply
    bitrate = int(getattr(info, "bitrate", 0) or 0)
    if not bitrate and length:
        bitrate = int(size * 8 / length)
    return AudioDetails(fields=fields, length_seconds=length,
                        size=size, cover=cover_bytes(path),
                        filetype=path.suffix.lstrip(".").lower(),
                        bitrate=bitrate)


def _read_video(path: Path) -> VideoDetails:
    subtitle = next((path.with_suffix(sfx).name
                     for sfx in kinds.SUBTITLE_SUFFIXES
                     if path.with_suffix(sfx).exists()), None)
    # the poster ladder lives with the poster engine (posters.find_poster);
    # a poster inside its own folder shows as "Alien (1979)/poster.jpg"
    poster = posters.find_poster(path)
    return VideoDetails(
        size=path.stat().st_size,
        container=path.suffix.lstrip(".").lower(),
        subtitle_name=subtitle,
        poster_name=_relative_name(poster, path.parent) if poster else None,
        poster_bytes=_read_bytes(poster) if poster else None,
    )


def _relative_name(path: Path, root: Path) -> str:
    """A sibling's display name: bare when it sits beside the video,
    "folder/name.jpg" when it sits one level down."""
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _read_book(path: Path) -> BookDetails:
    fields = {name: "" for name in BOOK_FIELDS}
    if path.suffix.lower() == ".epub":
        _, opf = epublib.read_opf(path)
        if opf:
            fields["title"] = epublib.dc_field(opf, "dc:title") or ""
            fields["author"] = epublib.dc_field(opf, "dc:creator") or ""
            fields["author sort"] = epublib.creator_file_as(opf) or ""
            fields["series"] = epublib.calibre_meta(opf, "calibre:series") or ""
            fields["series number"] = (
                epublib.calibre_meta(opf, "calibre:series_index") or "")
            fields["publisher"] = epublib.dc_field(opf, "dc:publisher") or ""
            fields["language"] = epublib.dc_field(opf, "dc:language") or ""
            fields["date"] = epublib.dc_field(opf, "dc:date") or ""
    return BookDetails(fields=fields, size=path.stat().st_size,
                       cover=cover_bytes(path))


def _read_image(path: Path) -> ImageDetails:
    data = path.read_bytes()
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size    # header only — no pixel decode
    except Exception:
        width = height = 0
    return ImageDetails(size=path.stat().st_size, data=data,
                        width=width, height=height)


def _read_folder(path: Path) -> FolderDetails:
    counts: dict[str, int] = {}
    # behind the tree (fs rule 5): the pane never delays a folder opening
    for entry in fs.list_dir_behind(path, fs.DETAILS):
        if entry.name.startswith("."):
            continue
        kind = kinds.kind_of(Path(entry.name), is_dir=entry.is_dir)
        counts[kind] = counts.get(kind, 0) + 1
    return FolderDetails(counts=counts)


def _read_vector(path: Path) -> VectorDetails:
    return VectorDetails(size=path.stat().st_size, suffix=path.suffix)


def _read_other(path: Path) -> OtherDetails:
    return OtherDetails(size=path.stat().st_size, suffix=path.suffix)


_READERS = {
    kinds.AUDIO: _read_audio,
    kinds.VIDEO: _read_video,
    kinds.BOOK: _read_book,
    kinds.IMAGE: _read_image,
    kinds.FOLDER: _read_folder,
    kinds.VECTOR: _read_vector,
    kinds.OTHER: _read_other,
}


def cover_bytes(path: Path) -> bytes | None:
    """Embedded cover art for audio/books, or None."""
    ext = path.suffix.lower()
    try:
        if ext == ".mp3":
            from mutagen.id3 import ID3
            for frame in ID3(str(path)).getall("APIC"):
                return frame.data
        elif ext == ".flac":
            from mutagen.flac import FLAC
            pics = FLAC(str(path)).pictures
            return pics[0].data if pics else None
        elif ext in (".m4a", ".mp4", ".m4v", ".mov"):
            from mutagen.mp4 import MP4
            covr = (MP4(str(path)).tags or {}).get("covr")
            return bytes(covr[0]) if covr else None
        elif ext == ".epub":
            return epublib.extract_cover_bytes(path)
    except Exception:
        return None
    return None


# -- bulk (multi-file) details --------------------------------------------------


@dataclass(frozen=True)
class BulkDetails:
    kind: str
    fields: dict[str, str]      # union of every file's tags; "" where mixed
    mixed: frozenset[str]       # field names whose values diverge
    cover: bytes | None         # the common cover, when unanimous
    cover_mixed: bool
    length_seconds: float       # totals across the selection
    size: int
    filetypes: tuple[str, ...] = ()     # every suffix present, sorted
    bitrates: tuple[int, int] = (0, 0)  # (low, high) bits per second


def read_bulk(paths: list[Path]) -> BulkDetails:
    """Merge ``read_details`` over same-kind ``paths``. May raise."""
    kind = kinds.kind_of(paths[0])
    standard = AUDIO_FIELDS if kind == kinds.AUDIO else BOOK_FIELDS
    all_details = [read_details(p) for p in paths]
    names = list(standard) + sorted(
        {n for d in all_details for n in d.fields} - set(standard))
    fields: dict[str, str] = {}
    mixed: set[str] = set()
    for name in names:
        values = {d.fields.get(name, "") for d in all_details}
        if len(values) == 1:
            fields[name] = values.pop()
        else:
            fields[name] = ""
            mixed.add(name)
    covers = [getattr(d, "cover", None) for d in all_details]
    cover_mixed = any(c != covers[0] for c in covers)
    # a VBR album diverges file by file, so the pane shows the range
    rates = [r for r in (getattr(d, "bitrate", 0) for d in all_details) if r]
    return BulkDetails(
        kind=kind, fields=fields, mixed=frozenset(mixed),
        cover=None if cover_mixed else covers[0], cover_mixed=cover_mixed,
        length_seconds=sum(getattr(d, "length_seconds", 0.0)
                           for d in all_details),
        size=sum(getattr(d, "size", 0) for d in all_details),
        filetypes=tuple(sorted({t for t in (getattr(d, "filetype", "")
                                            for d in all_details) if t})),
        bitrates=(min(rates), max(rates)) if rates else (0, 0))


def save_bulk(paths: list[Path], fields: dict[str, str],
              art: bytes | None = None) -> list[tuple[Path, Exception]]:
    """Write ``fields`` (and ``art``) to every path; carries on past
    failures and returns them as (path, error) pairs."""
    errors: list[tuple[Path, Exception]] = []
    for path in paths:
        try:
            if art is not None:
                write_cover(path, art)
            if fields:
                write_details(path, fields)
        except Exception as error:
            errors.append((path, error))
    return errors


def bulk_paths_for_folder(path: Path) -> list[Path] | None:
    """The folder's bulk-editable children, or None when the folder
    doesn't qualify. Rules (Nick's artist/album/track layout): leaf
    folders only — any subfolder disqualifies ("album" yes, "artist" no) —
    and the writable children must all share one kind; unwritable files
    (cover.jpg, .nfo, …) are ignored."""
    try:
        entries = fs.list_dir_behind(path, fs.DETAILS)
    except OSError:
        return None
    by_kind: dict[str, list[Path]] = {}
    for entry in entries:
        if entry.is_dir:
            return None
        if entry.name.startswith("."):
            continue
        child = path / entry.name
        if can_write(child):
            by_kind.setdefault(kinds.kind_of(child, is_dir=False),
                               []).append(child)
    if len(by_kind) != 1:
        return None
    return next(iter(by_kind.values()))


# -- write half ---------------------------------------------------------------


def can_write(path: Path) -> bool:
    """True when ``write_details`` has a writer for this path."""
    kind = kinds.kind_of(path)
    if kind == kinds.AUDIO:
        return True
    if kind == kinds.BOOK:
        return path.suffix.lower() == ".epub"
    return False


def write_details(path: Path, fields: dict[str, str]) -> None:
    """Write metadata ``fields`` back to ``path``. May raise."""
    forget(path)
    kind = kinds.kind_of(path)
    if kind == kinds.AUDIO:
        _write_audio(path, fields)
    elif kind == kinds.BOOK and path.suffix.lower() == ".epub":
        epublib.write_metadata(path, fields)
    else:
        raise ValueError(f"{path.name}: no metadata writer for this kind")


def _write_audio(path: Path, fields: dict[str, str]) -> None:
    from mutagen import File as MutagenFile
    audio = MutagenFile(str(path), easy=True)
    if audio is None:
        raise ValueError(f"{path.name}: unrecognized audio file")
    if audio.tags is None:
        audio.add_tags()
    for name, value in fields.items():
        if value:
            audio[name] = [value]
        elif name in audio:
            del audio[name]
    audio.save()


def write_cover(path: Path, data: bytes) -> None:
    """Embed ``data`` as the (only) cover art. May raise."""
    forget(path)
    ext = path.suffix.lower()
    mime = ("image/png" if data[:8] == b"\x89PNG\r\n\x1a\n"
            else "image/jpeg")
    if ext == ".mp3":
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError
        try:
            id3 = ID3(str(path))
        except ID3NoHeaderError:
            id3 = ID3()
        id3.delall("APIC")
        id3.add(APIC(encoding=3, mime=mime, type=3, desc="cover", data=data))
        id3.save(str(path))
    elif ext == ".flac":
        from mutagen.flac import FLAC, Picture
        flac = FLAC(str(path))
        flac.clear_pictures()
        picture = Picture()
        picture.type = 3
        picture.mime = mime
        picture.data = data
        flac.add_picture(picture)
        flac.save()
    elif ext in (".m4a", ".mp4"):
        from mutagen.mp4 import MP4, MP4Cover
        fmt = (MP4Cover.FORMAT_PNG if mime == "image/png"
               else MP4Cover.FORMAT_JPEG)
        mp4 = MP4(str(path))
        mp4["covr"] = [MP4Cover(data, imageformat=fmt)]
        mp4.save()
    else:
        raise ValueError(f"no album-art writer for {ext or path.name}")


def rename(path: Path, new_name: str) -> Path:
    """Rename ``path`` within its directory; returns the new path.

    A CASE-ONLY rename is the same file, not a collision (Nick, 2026-09-02:
    "…Yet to be.mp3" → "…Yet to Be.mp3" was refused as "already exists").
    On a case-blind volume ``target.exists()`` is the file ITSELF, so the
    refuse-overwrite guard asks ``samefile`` before refusing, and the
    respell goes through ``casing.rename`` — the same halfway-name dance
    folders need, because SMB treats a case-only rename as a no-op.
    """
    new_name = new_name.strip()
    if not new_name or "/" in new_name or new_name in (".", ".."):
        raise ValueError(f"invalid filename: {new_name!r}")
    if new_name == path.name:
        return path
    target = path.with_name(new_name)
    # only a case-only pair may be "the same file"; two DIFFERENT names
    # that share an inode are hardlinks, and clobbering one is a real loss
    case_only = new_name.lower() == path.name.lower()
    if target.exists() and not (case_only and _same_file(path, target)):
        raise FileExistsError(f"{new_name} already exists")
    if case_only:
        casing.rename(path, target)
    else:
        path.rename(target)
    forget(path)            # the old name's answer, and anything under it
    forget(target)          # …and whatever the new name used to be
    return target


def _same_file(a: Path, b: Path) -> bool:
    """Whether two paths are one file on this filesystem — ``casing``'s
    ``same_dir``, for the rename guard."""
    try:
        return a.samefile(b)
    except OSError:
        return False


def create_folder(parent: Path, base: str = "untitled folder") -> Path:
    """Finder's flow: mkdir under the first free "untitled folder[ N]"
    name and return it. May raise OSError."""
    target = parent / base
    n = 2
    while target.exists():
        target = parent / f"{base} {n}"
        n += 1
    target.mkdir()
    forget(parent)          # the parent's album-folder probe just changed
    return target


RECYCLE_DIR = "#recycle"
"""Synology's recycle bin, at the root of every share that has one on."""


def trash(path: Path) -> str:
    """Send ``path`` somewhere it can come back from; returns where, for
    the toast. Trash IS the undo — that is the design that keeps delete
    out of the confirm-modal trap. May raise; never deletes outright.

    An SMB share has no macOS Trash (Nick, 2026-11-29: every ^DEL on the
    NAS failed "Directory not found", the legacy API's way of saying so;
    the modern one says "the volume doesn't have one"). A Synology share
    with its recycle bin on has ``#recycle`` at its root, so the item is
    RENAMED into it at the same relative path — the layout Synology's
    own delete hook uses, and a rename on one volume cannot lose data
    whatever the bin's settings are. A volume with neither refuses.
    """
    from send2trash import send2trash
    try:
        send2trash(str(path))
        where = "Trash"
    except OSError as error:
        bin_ = _recycle_for(path)
        if bin_ is None:
            raise OSError(f"{path.name}: this volume has no Trash and no "
                          f"recycle bin, so nothing was deleted") from error
        _recycle(path, bin_)
        where = "the NAS recycle bin"
    forget(path)
    forget(path.parent)     # one child fewer: the bulk probe may flip
    return where


def _volume_root(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    while not os.path.ismount(path) and path.parent != path:
        path = path.parent
    return path


def _recycle_for(path: Path) -> Path | None:
    root = _volume_root(path.parent)
    bin_ = root / RECYCLE_DIR
    if root == Path("/") or not bin_.is_dir():
        return None
    if bin_ == path or bin_ in path.parents:
        return None             # already in the bin: nowhere further to go
    return bin_


def _recycle(path: Path, bin_: Path) -> None:
    """Rename ``path`` into ``bin_`` at its share-relative path; a name
    already there gets " (2)", " (3)"… — refuse-overwrite, like
    everything else that writes."""
    relative = Path(os.path.abspath(path)).relative_to(bin_.parent)
    target = bin_ / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    stem, suffix = target.stem, target.suffix
    if path.is_dir():
        stem, suffix = target.name, ""
    n = 1
    while os.path.lexists(target):
        n += 1
        target = target.with_name(f"{stem} ({n}){suffix}")
    os.rename(path, target)


def save_details(path: Path, new_name: str, fields: dict[str, str],
                 art: bytes | None = None) -> Path:
    """The pane's save: write ``art`` and ``fields`` (when writable), then
    rename. Writes go to the original path, so the rename comes last;
    returns the (possibly new) path.
    """
    if art is not None:
        write_cover(path, art)
    if fields and can_write(path):
        write_details(path, fields)
    return rename(path, new_name)


def extract_cover(path: Path, overwrite: bool = False) -> Path:
    """Write the book's embedded cover next to it as cover.jpg/.png
    (named for its actual format). Raises when there is no cover or (unless
    ``overwrite``) the target already exists."""
    data = cover_bytes(path)
    if not data:
        raise ValueError(f"{path.name}: no embedded cover")
    ext = ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg"
    target = path.parent / f"cover{ext}"
    if target.exists() and not overwrite:
        raise FileExistsError(f"{target.name} already exists")
    target.write_bytes(data)
    return target


def create_opf(path: Path, overwrite: bool = False) -> Path:
    """Write a Calibre-style metadata.opf beside the book, from its
    embedded metadata. Raises when the target already exists (unless
    ``overwrite``)."""
    target = path.parent / "metadata.opf"
    if target.exists() and not overwrite:
        raise FileExistsError("metadata.opf already exists")
    details = read_details(path)
    assert isinstance(details, BookDetails)
    has_cover = (path.parent / "cover.jpg").exists()
    target.write_text(epublib.make_metadata_opf(details.fields, has_cover),
                      encoding="utf-8")
    return target


def probe_video_title(path: Path) -> str | None:
    """The container's embedded title tag (what VLC shows), or None.

    A header read now (``container.read_title``), not an ffprobe spawn —
    fast enough that the worker thread is politeness rather than
    necessity. The seam is kept: the UI monkeypatches this name.
    """
    return container.read_title(path)


def probe_video_codec(path: Path) -> str | None:
    """The video track's codec as the standard names it ("H.265"), or None.

    A header read (``container.read_video_codec``), on the same seam as
    ``probe_video_title`` and read by the same worker — never on the
    event loop, because the header lives on the NAS.
    """
    return container.read_video_codec(path)
