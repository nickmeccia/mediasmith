"""Shrinking a comic (comics.py, todo-6; the stepper wizard 2026-12-19).

Everything here runs on JPEGs made in the test — never on the real
books in ~/Documents/Comics, which this feature REWRITES IN PLACE.
"""
import random

import pytest
from PIL import Image

from mediasmith import comics
from mediasmith.comics import Settings


def make_page(path, width=1988, height=3056, quality=100, colour=(200, 40, 40),
              subsampling=0):
    """A page shaped like the real thing: big, q100, 4:4:4 — which is
    what Nick's files actually are."""
    image = Image.new("RGB", (width, height), colour)
    # some detail, or JPEG compresses a flat rectangle to nothing and
    # the sizes stop being comparable to a real page
    for y in range(0, height, 7):
        for x in range(0, width, 11):
            image.putpixel((x, y), ((x * 7) % 256, (y * 3) % 256, 90))
    image.save(path, "JPEG", quality=quality, subsampling=subsampling)
    return path


def pages(folder):
    return [comics.measure(p) for p in comics.pages_of(folder)]


@pytest.fixture()
def book(tmp_path):
    folder = tmp_path / "Scratch 001"
    folder.mkdir()
    for n in range(4):
        make_page(folder / f"page-{n:03}.jpg", 600, 900)
    return folder


def test_a_run_of_pages_is_a_comic(book):
    assert comics.probe(book) is True


def test_an_album_folder_is_not(tmp_path):
    """A music folder has a cover.jpg in it and is not a comic."""
    folder = tmp_path / "Album"
    folder.mkdir()
    make_page(folder / "cover.jpg", 600, 600)
    make_page(folder / "back.jpg", 600, 600)
    make_page(folder / "disc.jpg", 600, 600)
    (folder / "01 Song.mp3").write_bytes(b"not really audio")
    assert comics.probe(folder) is False


def test_two_images_are_not_a_comic(tmp_path):
    folder = tmp_path / "Pics"
    folder.mkdir()
    make_page(folder / "a.jpg", 600, 600)
    make_page(folder / "b.jpg", 600, 600)
    assert comics.probe(folder) is False


# -- reading the source back -----------------------------------------------------

@pytest.mark.parametrize("quality", [30, 50, 75, 85, 90, 92, 95, 100])
def test_a_pillow_page_reads_back_as_its_own_quality(tmp_path, quality):
    page = comics.measure(make_page(tmp_path / "p.jpg", 64, 64, quality))
    assert page.quality == quality


@pytest.mark.parametrize("code, name", [(0, "4:4:4"), (1, "4:2:2"),
                                        (2, "4:2:0")])
def test_a_page_reads_back_as_its_own_chroma(tmp_path, code, name):
    page = comics.measure(make_page(tmp_path / "p.jpg", 64, 64,
                                    subsampling=code))
    assert page.chroma == name
    assert page.jpeg is True


def test_a_page_that_is_not_a_jpeg_starts_at_the_top(tmp_path):
    """Nothing to read back: quality 100, 4:4:4, its own height."""
    Image.new("RGB", (300, 450), (1, 2, 3)).save(tmp_path / "p.png")
    page = comics.measure(tmp_path / "p.png")
    assert (page.quality, page.chroma, page.height) == (100, "4:4:4", 450)
    assert page.jpeg is False


def test_a_greyscale_page_has_no_chroma(tmp_path):
    Image.new("L", (64, 64), 128).save(tmp_path / "g.jpg", quality=90)
    page = comics.measure(tmp_path / "g.jpg")
    assert page.chroma is None and page.quality == 90


def test_the_fields_start_at_the_highest_value_any_page_has(tmp_path):
    folder = tmp_path / "Book"
    folder.mkdir()
    make_page(folder / "a.jpg", 300, 450, 90, subsampling=2)
    make_page(folder / "b.jpg", 300, 460, 95, subsampling=1)
    start = comics.defaults(pages(folder))
    assert start == Settings(quality=95, chroma="4:2:2", height=460)


def test_the_first_state_changes_nothing(book):
    found = pages(book)
    start = comics.defaults(found)
    assert not any(comics.touches(p, start) for p in found)
    estimate = comics.estimate(found, start)
    assert estimate.after == estimate.before and estimate.changed == 0


# -- the steppers ------------------------------------------------------------------

def test_the_steppers_clamp_at_their_ends():
    settings = Settings(quality=98, chroma="4:4:4", height=3000)
    assert settings.nudged("quality", 5, 3000).quality == 100
    assert settings.nudged("height", 100, 3000).height == 3000   # no upscale
    assert settings.nudged("chroma", 1, 3000).chroma == "4:4:4"  # no wrap
    low = Settings(quality=12, chroma="4:2:0", height=520)
    assert low.nudged("quality", -5, 3000).quality == comics.QUALITY_MIN
    assert low.nudged("height", -100, 3000).height == comics.HEIGHT_MIN
    assert low.nudged("chroma", -1, 3000).chroma == "4:2:0"


def test_chroma_steps_through_the_scale_in_order():
    settings = Settings(chroma="4:4:4")
    assert settings.nudged("chroma", -1, 0).chroma == "4:2:2"
    assert settings.nudged("chroma", -1, 0).nudged(
        "chroma", -1, 0).chroma == "4:2:0"


# -- never above the source -----------------------------------------------------------

def test_no_page_is_encoded_above_its_own_source(tmp_path):
    """Re-encoding a q92 page at q95 spends bytes on q92's artifacts
    (Black Tower grew 8% that way, 2026-12-02)."""
    page = comics.measure(make_page(tmp_path / "p.jpg", 300, 450, 92,
                                    subsampling=2))
    target = comics.effective(page, Settings(95, "4:4:4", 9999))
    assert target == Settings(92, "4:2:0", 450)
    assert not comics.touches(page, Settings(95, "4:4:4", 9999))


def test_a_mixed_book_leaves_its_lower_pages_alone(tmp_path):
    folder = tmp_path / "Book"
    folder.mkdir()
    make_page(folder / "a.jpg", 300, 450, 85)
    make_page(folder / "b.jpg", 300, 450, 100)
    make_page(folder / "c.jpg", 300, 450, 100)
    events = list(comics.apply(pages(folder), Settings(90, "4:4:4", 450)))
    kinds = {e.path.name: type(e).__name__ for e in events}
    assert kinds == {"a.jpg": "Kept", "b.jpg": "Shrunk", "c.jpg": "Shrunk"}


# -- the estimate ---------------------------------------------------------------------

def test_the_sample_skips_the_ads_at_the_back():
    """The back of a book is ads and letters pages (Nick, 2026-12-19)."""
    assert comics.sample_indices(32) == [0, 16, 21]
    assert comics.sample_indices(200) == [0, 21, 100]
    assert comics.sample_indices(12) == [0, 6]          # 12 - 6 = page 6
    assert comics.sample_indices(1) == [0]
    assert comics.sample_indices(0) == []


def test_the_estimate_is_for_the_whole_selection(book):
    found = pages(book)
    estimate = comics.estimate(found, Settings(85, "4:2:0", 900))
    assert estimate.before == sum(p.stat().st_size for p in book.iterdir())
    assert estimate.changed == 4 and estimate.pages == 4
    assert 0 < estimate.after < estimate.before


def test_a_single_image_is_estimated_exactly(tmp_path):
    path = make_page(tmp_path / "p.jpg", 600, 900)
    page = comics.measure(path)
    settings = Settings(85, "4:2:0", 900)
    estimate = comics.estimate([page], settings)
    assert estimate.exact
    assert estimate.after == len(comics.encode(Image.open(path), settings))


def test_an_estimate_can_be_cancelled(book):
    assert comics.estimate(pages(book), Settings(85, "4:2:0", 900),
                           cancelled=lambda: True) is None


# -- applying -------------------------------------------------------------------------

def test_a_tall_page_is_capped_by_height_not_the_long_edge(tmp_path):
    """A spread is as tall as a page and twice as wide; capping its long
    edge would make each half blurrier than the pages around it."""
    folder = tmp_path / "Book"
    folder.mkdir()
    make_page(folder / "page.jpg", 1000, 1538)
    make_page(folder / "spread.jpg", 2000, 1538)
    make_page(folder / "short.jpg", 1000, 1200)         # under the cap
    list(comics.apply(pages(folder), Settings(100, "4:4:4", 1500)))
    with Image.open(folder / "page.jpg") as image:
        assert image.size == (975, 1500)
    with Image.open(folder / "spread.jpg") as image:
        assert image.size == (1951, 1500)               # height, not width
    with Image.open(folder / "short.jpg") as image:
        assert image.size == (1000, 1200)               # never upscaled


def test_applying_writes_the_chosen_settings(book):
    list(comics.apply(pages(book), Settings(88, "4:2:2", 800)))
    for page in pages(book):
        assert (page.quality, page.chroma, page.height) == (88, "4:2:2", 800)


def test_applying_replaces_the_pages_in_place(book):
    before = {p.name: p.stat().st_size for p in book.iterdir()}
    events = list(comics.apply(pages(book), Settings(85, "4:2:0", 900)))
    assert all(isinstance(e, comics.Shrunk) for e in events), events
    after = {p.name: p.stat().st_size for p in book.iterdir()}
    assert sorted(after) == sorted(before)           # same names, in order
    assert sum(after.values()) < sum(before.values()) / 2


def test_shrinking_twice_leaves_the_second_run_nothing_to_do(book):
    settings = Settings(85, "4:4:4", 800)
    list(comics.apply(pages(book), settings))
    before = {p.name: p.read_bytes() for p in book.iterdir()}
    events = list(comics.apply(pages(book), settings))
    assert all(isinstance(e, comics.Kept) for e in events), events
    assert {p.name: p.read_bytes() for p in book.iterdir()} == before


def noisy(width, height, seed=0):
    """Content JPEG cannot cheat on."""
    rng = random.Random(seed)
    image = Image.new("RGB", (width, height))
    image.putdata([(rng.randrange(256), rng.randrange(256),
                    rng.randrange(256)) for _ in range(width * height)])
    return image


def test_a_webp_book_comes_back_all_jpeg(tmp_path):
    """Lowering quality on a WebP book converts it — DS File is how Nick
    reads, and WebP across Synology's iOS apps is unreliable."""
    folder = tmp_path / "Book"
    folder.mkdir()
    for n in range(4):
        noisy(300, 450, n).save(folder / f"p{n}.webp", "WEBP", quality=60)
    events = list(comics.apply(pages(folder), Settings(85, "4:2:0", 450)))
    assert all(isinstance(e, comics.Shrunk) for e in events), events
    assert sorted(p.name for p in folder.iterdir()) == [
        "p0.jpg", "p1.jpg", "p2.jpg", "p3.jpg"]


def test_a_converted_page_never_clobbers_a_jpg_of_the_same_name(tmp_path):
    folder = tmp_path / "Book"
    folder.mkdir()
    for n in range(3):
        noisy(300, 450, n).save(folder / f"p{n}.webp", "WEBP")
    make_page(folder / "p0.jpg", 300, 450)
    jpg = (folder / "p0.jpg").read_bytes()
    events = list(comics.apply(pages(folder), Settings(80, "4:2:0", 450)))
    failed = [e for e in events if isinstance(e, comics.Failed)]
    assert [e.path.name for e in failed] == ["p0.webp"]
    assert (folder / "p0.webp").exists()
    assert (folder / "p0.jpg").read_bytes() != jpg   # p0.jpg was ITS page


def test_an_unreadable_page_is_not_measured(book):
    (book / "page-000.jpg").write_bytes(b"not an image at all")
    assert comics.measure(book / "page-000.jpg") is None


def test_nothing_is_written_while_only_estimating(book):
    before = {p.name: p.read_bytes() for p in book.iterdir()}
    comics.estimate(pages(book), Settings(70, "4:2:0", 600))
    assert {p.name: p.read_bytes() for p in book.iterdir()} == before


def test_a_single_image_is_a_book_of_one(book):
    page = sorted(book.iterdir())[0]
    assert comics.pages_of(page) == [page]


# -- the source row -------------------------------------------------------------------

def test_the_source_row_names_ranges_where_pages_disagree(tmp_path):
    folder = tmp_path / "Book"
    folder.mkdir()
    make_page(folder / "a.jpg", 300, 450, 90)
    make_page(folder / "b.jpg", 300, 460, 95, subsampling=2)
    assert comics.describe(pages(folder)) == "q90–q95 · 4:2:0–4:4:4 · 450–460 px tall"
    assert comics.describe(pages(folder)[:1]) == "q90 · 4:4:4 · 300×450"


# -- the preview's zoom (details.zoomed) -----------------------------------------------

def test_fit_shows_the_whole_page_inside_the_room():
    from mediasmith.details import zoomed
    page = Image.new("RGB", (1000, 1500))
    shown = zoomed(page, page.size, "fit", "top", (400, 300))
    assert shown.size == (200, 300)


def test_100_percent_is_one_source_pixel_per_screen_pixel():
    """A lowered height is scaled back up, so the source and the result
    show the same patch of drawing at the same size."""
    from mediasmith.details import zoomed
    source = Image.new("RGB", (1000, 1500))
    result = source.resize((500, 750))
    for picture in (source, result):
        assert zoomed(picture, source.size, "100%", "middle",
                      (400, 300)).size == (400, 300)
    assert zoomed(source, source.size, "200%", "bottom",
                  (400, 300)).size == (400, 300)
