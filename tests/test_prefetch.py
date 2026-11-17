import threading
import time

import pytest

from mediasmith import fs, prefetch


@pytest.fixture(autouse=True)
def fresh_cache():
    fs.clear_cache()
    yield
    fs.clear_cache()


def tree(root):
    for rel in ("A/a1/x", "A/a2", "B/b1", "C/c1/deep/deeper", ".hidden/h1"):
        (root / rel).mkdir(parents=True)
    (root / "A" / "song.mp3").write_text("x")
    return root


def listed(monkeypatch):
    seen = []
    real = fs._read_listing

    def spy(path, key):
        seen.append(key)
        return real(path, key)
    monkeypatch.setattr(fs, "_read_listing", spy)
    return seen


def test_crawl_lists_two_levels_breadth_first(tmp_path, monkeypatch):
    root = tree(tmp_path / "lib")
    seen = listed(monkeypatch)
    assert prefetch._Crawler()._crawl(root, 0)
    rel = [str(p)[len(str(root)):] or "/" for p in map(type(root), seen)]
    assert rel == ["/", "/A", "/B", "/C",             # the start, level 1
                   "/A/a1", "/A/a2", "/B/b1", "/C/c1"]  # level 2, then stop
    # hidden folders are not crawled; level 3 is never reached
    assert not any("hidden" in r or "deep" in r for r in rel)


def test_a_moved_cursor_stops_the_crawl(tmp_path, monkeypatch):
    root = tree(tmp_path / "lib")
    crawler = prefetch._Crawler()
    seen = []
    real = fs._read_listing

    def move_after_first(path, key):
        seen.append(key)
        crawler._generation += 1        # the cursor moved mid-listing
        return real(path, key)
    monkeypatch.setattr(fs, "_read_listing", move_after_first)
    assert not crawler._crawl(root, crawler._generation)
    assert seen == [str(root)]


def test_idle_stops_the_crawl(tmp_path, monkeypatch):
    root = tree(tmp_path / "lib")
    crawler = prefetch._Crawler()
    crawler._last_key = time.monotonic() - prefetch.IDLE_SECONDS - 1
    seen = listed(monkeypatch)
    assert not crawler._crawl(root, 0)
    assert seen == []


def test_crawl_fills_the_cache_for_the_tree(tmp_path, monkeypatch):
    root = tree(tmp_path / "lib")
    prefetch._Crawler()._crawl(root, 0)

    def no_listing(path):
        raise AssertionError("scandir after a prefetch")
    monkeypatch.setattr(fs.os, "scandir", no_listing)
    assert [c.name for c in fs.cached_children(root / "A")] == ["a1", "a2", "song.mp3"]


def test_background_waits_while_foreground_holds_a_claim():
    order = []
    with fs.claim(fs.FOREGROUND):
        t = threading.Thread(
            target=lambda: (fs.turn(fs.TOTALS), order.append("totals")))
        t.start()
        time.sleep(0.2)
        order.append("foreground done")
    t.join(2)
    assert order == ["foreground done", "totals"]


def test_turn_gives_up_when_told_to_stop():
    with fs.claim(fs.NEAR):
        start = time.monotonic()
        fs.turn(fs.DEEP, should_stop=lambda: True)
        assert time.monotonic() - start < 0.5


def test_near_does_not_wait_for_totals_or_deep():
    with fs.claim(fs.TOTALS), fs.claim(fs.DEEP):
        assert fs.turn(fs.NEAR) < 0.05


def test_concurrent_readers_share_one_listing(tmp_path, monkeypatch):
    root = tree(tmp_path / "lib")
    calls = []
    real = fs.os.scandir

    def slow(path):
        calls.append(path)
        time.sleep(0.2)
        return real(path)
    monkeypatch.setattr(fs.os, "scandir", slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(fs.list_dir(root)))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(calls) == 1 and len(results) == 3
    assert results[0] == results[1] == results[2]


def test_totals_budget_does_not_count_waiting(tmp_path):
    root = tree(tmp_path / "lib")
    result = {}
    with fs.claim(fs.NEAR):
        t = threading.Thread(target=lambda: result.update(
            totals=fs.tree_totals(root, budget=0.3)))
        t.start()
        time.sleep(0.6)             # longer than the whole budget
    t.join(5)
    assert result["totals"].complete and result["totals"].files == 1
