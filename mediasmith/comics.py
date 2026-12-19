"""Shrink a comic to reading size — with the user choosing how.

Nick's problem, with his own files as the evidence (2026-10-31): a
single issue has gone from 30–60 MB to 150–280 MB, and the weight is in
the encoder settings (4:4:4 at q95–100) and in oversampled scans
(~3975 × 6113, a 600 DPI print scan), never in the drawing.

**Three choices, made by the user** (Nick, 2026-12-19). The first
version made all three itself — q85, 4:2:0, a 3000 px cap — and Nick
could not say what the tool did, because one rule is not optimal for
every book: measured with SSIMULACRA2 on his pages (2026-12-07), q85 →
q90 and 4:2:0 → 4:4:4 are each worth ~4 points on average, but which
one matters more swings by book (a colourful cover wants the chroma; a
q92 source wants the quality). So the action is now Image Trace's
shape: quality, chroma and height are steppers, the pane previews the
result, and apply writes it. This module is the engine under them.

**Every field starts at the source.** Quality is read back from the
JPEG's quantization tables (``estimate_quality``), chroma from its
sampling factors, height from its pixels; anything unreadable starts at
the top of its range (100, 4:4:4, the page's own height). Over a book,
each field starts at the HIGHEST value any page has, so the first state
is "change nothing", and the size row says so.

**No page is pushed above its own source.** A page is encoded at
``effective`` settings: the chosen quality, chroma and height, each
capped at what that page already is. Re-encoding a q92 page at q95
spends bytes reproducing q92's artifacts — Black Tower grew 8% that way
(2026-12-02) — and upsampling chroma or pixels adds nothing either. A
page whose effective settings equal its source is left untouched, which
is also why shrinking twice at the same settings is a no-op: this
encoder's output reads back as exactly the quality it was written at.

**Height is the cap, not the long edge.** A double-page spread is as
tall as a single page and twice as wide; capping its long edge would
blur each half below the pages around it.

Output is JPEG whatever went in: Synology's DS File is how Nick reads
these off the NAS, and WebP support across Synology's iOS apps is
unreliable and undocumented (checked 2026-10-31).
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator

from . import fs

__all__ = ["CHROMAS", "SUFFIXES", "Settings", "Page", "Estimate",
           "Shrunk", "Kept", "Failed", "probe", "iter_pages", "pages_of",
           "measure", "defaults", "effective", "touches", "sample_indices",
           "encode", "estimate", "describe", "apply", "estimate_quality"]

CHROMAS = ("4:2:0", "4:2:2", "4:4:4")
"""Chroma subsampling, least colour resolution first — the stepper's
order, and the order ``effective`` caps along."""

_SUBSAMPLING = {"4:4:4": 0, "4:2:2": 1, "4:2:0": 2}     # Pillow's codes
_FROM_SAMPLING = {code: name for name, code in _SUBSAMPLING.items()}

QUALITY_MIN = 10
QUALITY_STEP, QUALITY_BIG_STEP = 1, 5
"""⇧←→ moves five: 85, 90 and 95 are the stops worth comparing."""

HEIGHT_MIN = 500
HEIGHT_STEP, HEIGHT_BIG_STEP = 10, 100

SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}

SAMPLE_STORY_PAGE = 21
"""The third sample page's index: the last story page of a standard
22-page issue. The back of a book is ads and letters pages, which say
nothing about what the drawing costs (Nick, 2026-12-19)."""
SAMPLE_TAIL = 5
"""…or, in a book shorter than that, this many pages from the end."""


@dataclass(frozen=True)
class Settings:
    """What a page is, or what it will be made into."""
    quality: int = 100
    chroma: str = "4:4:4"
    height: int = 0

    def nudged(self, name: str, steps: int, tallest: int) -> Settings:
        """One arrow press: quality and height move ``steps`` (clamped;
        height never above ``tallest``), chroma steps through CHROMAS
        without wrapping — it is a scale, not a menu."""
        if name == "quality":
            value = min(100, max(QUALITY_MIN, self.quality + steps))
            return replace(self, quality=value)
        if name == "height":
            floor = min(HEIGHT_MIN, tallest)
            return replace(self, height=min(tallest,
                                            max(floor, self.height + steps)))
        if name == "chroma":
            at = CHROMAS.index(self.chroma) + (1 if steps > 0 else -1)
            return replace(self, chroma=CHROMAS[min(len(CHROMAS) - 1,
                                                    max(0, at))])
        raise KeyError(name)


@dataclass(frozen=True)
class Page:
    path: Path
    before: int                     # bytes on disk
    width: int
    height: int
    quality: int = 100              # read from its tables; 100 if not JPEG
    chroma: str | None = "4:4:4"    # None: greyscale, there is no chroma
    jpeg: bool = False

    @property
    def source(self) -> Settings:
        return Settings(self.quality, self.chroma or "4:4:4", self.height)


@dataclass(frozen=True)
class Estimate:
    """What the selection would weigh after. ``sampled`` pages were
    encoded and their ratio carried across the rest of the CHANGED pages
    — encoding every page twice, once to preview and once to keep, would
    double the slowest part of the job. Untouched pages count as they
    are."""
    before: int
    after: int
    sampled: int
    changed: int                    # pages the settings would rewrite
    pages: int

    @property
    def exact(self) -> bool:
        return self.sampled >= self.changed


@dataclass(frozen=True)
class Shrunk:
    path: Path
    before: int
    after: int


@dataclass(frozen=True)
class Kept:
    """A page left alone: the settings change nothing about it."""
    path: Path
    before: int


@dataclass(frozen=True)
class Failed:
    path: Path
    reason: str


def iter_pages(root: Path) -> Iterator[Path]:
    """The images in ``root``, in reading order. One level only: a comic
    folder is a flat run of pages."""
    try:
        entries = fs.list_dir(root)     # fs rule 7: the cached listing
    except OSError:
        return
    for name in sorted(e.name for e in entries if not e.is_dir):
        if Path(name).suffix.lower() in SUFFIXES:
            yield root / name


def pages_of(target: Path) -> list[Path]:
    """A folder's pages, or a single image as a book of one."""
    if target.is_dir():
        return list(iter_pages(target))
    return [target] if target.suffix.lower() in SUFFIXES else []


OTHER_MEDIA = {".mp3", ".flac", ".m4a", ".opus", ".wav", ".aac", ".ogg",
               ".mkv", ".mp4", ".m4v", ".avi", ".mov",
               ".epub", ".mobi", ".azw3", ".pdf", ".cbz", ".cbr"}


def probe(root: Path) -> bool:
    """Whether this folder looks like a run of PAGES.

    Three or more images and nothing else that is media. The second half
    is what keeps the button off an album folder, which has a cover.jpg
    in it and is not a comic (todo-6).
    """
    images = 0
    try:
        # the cached listing, behind the tree: not one stat per entry
        # (fs rule 1 — 3,031 round trips on the Music Library)
        entries = fs.list_dir_behind(root, fs.DETAILS)
    except OSError:
        return False
    for entry in entries:
        if entry.is_dir:
            continue
        suffix = Path(entry.name).suffix.lower()
        if suffix in SUFFIXES:
            images += 1
        elif suffix in OTHER_MEDIA:
            return False
    return images >= 3


# -- reading a page's settings back out of its header ---------------------------

_LUMA = (16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
         14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
         18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
         49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99)
_CHROMA = (17, 18, 24, 47, 99, 99, 99, 99, 18, 21, 26, 66, 99, 99, 99, 99,
           24, 26, 56, 99, 99, 99, 99, 99, 47, 66, 99, 99, 99, 99, 99, 99,
           *([99] * 32))
"""The JPEG standard's example tables (Annex K), in natural order — what
libjpeg, and so Pillow, scales by quality."""


def _scaled(base: tuple, quality: int) -> tuple:
    """libjpeg's jpeg_quality_scaling, clamped to baseline's 1–255."""
    scale = 5000 // quality if quality < 50 else 200 - quality * 2
    return tuple(min(255, max(1, (value * scale + 50) // 100))
                 for value in base)


_STANDARD = {q: (_scaled(_LUMA, q), _scaled(_CHROMA, q))
             for q in range(1, 101)}


def estimate_quality(tables: dict) -> int:
    """The libjpeg quality whose tables are closest to ``tables`` (Pillow's
    ``image.quantization``). Exact for anything libjpeg-family wrote — a
    Pillow page reads back as the number it was saved at — and the
    nearest standard step for an encoder with its own tables (Animal
    Castle's reads as ~q90). Ties go to the higher quality."""
    luma = tuple(tables.get(0, ()))
    chroma = tuple(tables.get(1, ()))
    if len(luma) != 64:
        return 100
    best, best_cost = 100, None
    for quality in range(100, 0, -1):
        std_luma, std_chroma = _STANDARD[quality]
        cost = sum(abs(a - b) for a, b in zip(luma, std_luma))
        if len(chroma) == 64:
            cost += sum(abs(a - b) for a, b in zip(chroma, std_chroma))
        if best_cost is None or cost < best_cost:
            best, best_cost = quality, cost
    return best


def measure(path: Path) -> Page | None:
    """A page's size and settings, from its header — no decode."""
    from PIL import Image, JpegImagePlugin
    try:
        before = path.stat().st_size
        with Image.open(path) as image:
            width, height = image.size
            if image.format != "JPEG":
                chroma = None if image.mode in ("L", "LA", "1") else "4:4:4"
                return Page(path, before, width, height, chroma=chroma)
            quality = estimate_quality(image.quantization)
            if image.mode == "L":
                chroma = None
            else:
                chroma = _FROM_SAMPLING.get(
                    JpegImagePlugin.get_sampling(image), "4:4:4")
            return Page(path, before, width, height, quality, chroma, True)
    except Exception:
        return None


def defaults(pages) -> Settings:
    """Where the steppers start: each field at the highest value any page
    has, so the first state changes nothing."""
    pages = list(pages)
    if not pages:
        return Settings()
    chromas = [p.chroma for p in pages if p.chroma is not None]
    return Settings(
        quality=max(p.quality for p in pages),
        chroma=(max(chromas, key=CHROMAS.index) if chromas else "4:4:4"),
        height=max(p.height for p in pages))


def effective(page: Page, settings: Settings) -> Settings:
    """What ``page`` would actually be encoded at: each choice capped at
    the page's own source (the module docstring says why)."""
    chroma = settings.chroma
    if page.chroma is not None:
        chroma = CHROMAS[min(CHROMAS.index(settings.chroma),
                             CHROMAS.index(page.chroma))]
    return Settings(quality=min(settings.quality, page.quality),
                    chroma=chroma,
                    height=min(settings.height or page.height, page.height))


def touches(page: Page, settings: Settings) -> bool:
    """Whether ``settings`` would rewrite ``page`` at all."""
    target = effective(page, settings)
    if target.quality != page.quality or target.height != page.height:
        return True
    return page.chroma is not None and target.chroma != page.chroma


def sample_indices(count: int) -> list[int]:
    """The pages encoded to estimate a book: the first, the middle, and
    the last story page — never the ads at the back."""
    if count <= 0:
        return []
    story = max(0, min(SAMPLE_STORY_PAGE, count - 1 - SAMPLE_TAIL))
    return sorted({0, count // 2, story})


# -- encoding -------------------------------------------------------------------

def encode(image, settings: Settings) -> bytes:
    """``image`` (a loaded PIL image) as this module's JPEG at
    ``settings``. Never upscales."""
    from PIL import Image
    if settings.height and image.height > settings.height:
        width = max(1, round(image.width * settings.height / image.height))
        image = image.resize((width, settings.height), Image.LANCZOS)
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    options = {"quality": settings.quality, "optimize": True,
               "progressive": True}
    if image.mode == "RGB":
        options["subsampling"] = _SUBSAMPLING[settings.chroma]
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", **options)
    return buffer.getvalue()


def _page_bytes(page: Page, settings: Settings) -> bytes:
    from PIL import Image
    with Image.open(page.path) as image:
        image.load()
        return encode(image, effective(page, settings))


def estimate(pages, settings: Settings,
             cancelled: Callable[[], bool] = lambda: False) -> Estimate | None:
    """Encode the sample pages at ``settings`` and carry their ratio
    across the rest. Thread-only. None when ``cancelled`` says to stop."""
    pages = list(pages)
    before = sum(p.before for p in pages)
    changed = [p for p in pages if touches(p, settings)]
    kept = before - sum(p.before for p in changed)
    if not changed:
        return Estimate(before, before, 0, 0, len(pages))
    picks = [pages[i] for i in sample_indices(len(pages))
             if touches(pages[i], settings)]
    if not picks:                       # every sample page is untouched
        picks = [changed[0]]
    sample_before = sample_after = 0
    for page in picks:
        if cancelled():
            return None
        try:
            size = len(_page_bytes(page, settings))
        except Exception:
            continue
        sample_before += page.before
        sample_after += size            # a page may grow
    if not sample_before:
        return Estimate(before, before, 0, len(changed), len(pages))
    ratio = sample_after / sample_before
    after = kept + round(sum(p.before for p in changed) * ratio)
    return Estimate(before, after, len(picks), len(changed), len(pages))


def _span(values, fmt) -> str:
    low, high = min(values), max(values)
    return fmt(low) if low == high else f"{fmt(low)}–{fmt(high)}"


def describe(pages) -> str:
    """The source row: what the selection is now, as ranges where its
    pages disagree — ``q92 · 4:4:4 · 1988×3057``."""
    pages = list(pages)
    if not pages:
        return ""
    jpegs = [p for p in pages if p.jpeg]
    parts = []
    if jpegs:
        parts.append(_span([p.quality for p in jpegs], lambda q: f"q{q}"))
    if len(jpegs) < len(pages):
        parts.append("not JPEG" if not jpegs
                     else f"{len(pages) - len(jpegs)} not JPEG")
    chromas = sorted({p.chroma for p in jpegs if p.chroma is not None},
                     key=CHROMAS.index)
    if chromas:
        parts.append(chromas[0] if len(chromas) == 1
                     else f"{chromas[0]}–{chromas[-1]}")
    if len(pages) == 1:
        parts.append(f"{pages[0].width}×{pages[0].height}")
    else:
        parts.append(_span([p.height for p in pages], lambda h: f"{h}")
                     + " px tall")
    return " · ".join(parts)


def apply(pages, settings: Settings) -> Iterator[Shrunk | Kept | Failed]:
    """Do it, one page at a time, IN PLACE.

    A generator so the caller can report progress and stop; thread-only.
    Each page is written to a temporary file beside itself and renamed
    over the original, so an interrupted run leaves whole pages, never
    half of one. A page the settings do not change is not touched.
    """
    for page in pages:
        if not touches(page, settings):
            yield Kept(page.path, page.before)
            continue
        target = page.path.with_suffix(".jpg")
        if target != page.path and target.exists():
            # p1.webp beside a p1.jpg: two pages, never one clobbering
            # the other
            yield Failed(page.path, f"{target.name} already exists")
            continue
        try:
            data = _page_bytes(page, settings)
        except Exception as error:
            yield Failed(page.path, str(error))
            continue
        temporary = page.path.with_name(page.path.name + ".shrinking")
        try:
            temporary.write_bytes(data)
            os.replace(temporary, target)
            if target != page.path:         # .png became .jpg
                page.path.unlink(missing_ok=True)
        except OSError as error:
            temporary.unlink(missing_ok=True)
            yield Failed(page.path, str(error))
            continue
        yield Shrunk(target, page.before, len(data))
