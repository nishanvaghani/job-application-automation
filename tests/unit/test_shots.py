"""Small screenshots, and never a lost or damaged one."""
import io
import os
import random
import threading

import pytest
from PIL import Image, ImageDraw

from src import shots


def form(w=1280, h=1500, seed=1):
    im, rnd = Image.new("RGB", (w, h), "white"), random.Random(seed)
    d = ImageDraw.Draw(im)
    for y in range(10, h - 20, 16):
        d.text((20, y), "".join(rnd.choice("abcdefgh ijkl MNOP") for _ in range(150)), fill=(20, 30, 30))
    d.rectangle((20, 40, 400, 70), outline=(200, 0, 0), width=2)
    b = io.BytesIO()
    im.save(b, "PNG", compress_level=1)
    return b.getvalue()


def noise():
    b = io.BytesIO()
    Image.frombytes("RGB", (300, 300), random.Random(3).randbytes(270000)).save(b, "PNG")
    return b.getvalue()


class Page:
    def __init__(self, data):
        self.data = data

    def screenshot(self, **k):
        assert "path" not in k and k["full_page"] is True
        return self.data


def test_smaller_same_size_still_png():
    raw = form()
    out = shots.shrink(raw)
    a, b = Image.open(io.BytesIO(raw)).convert("RGB"), Image.open(io.BytesIO(out))
    assert len(out) < len(raw) * 0.6 and b.format == "PNG" and b.size == a.size
    r, g, bl = b.convert("RGB").getpixel((200, 40))
    assert r > 150 and g < 60 and bl < 60                      # a red error box stays red


@pytest.mark.parametrize("raw", [b"", b"not a picture", form()[:500], noise()])
def test_anything_it_cannot_shrink_well_is_kept_as_it_was(raw):
    assert shots.shrink(raw) == raw


def test_shrinking_twice_changes_nothing():
    once = shots.shrink(form())
    assert shots.shrink(once) == once


def test_failure_inside_the_image_library_keeps_the_original(monkeypatch, tmp_path):
    monkeypatch.setattr(Image, "open", lambda *a: (_ for _ in ()).throw(MemoryError()))
    shots.save(Page(b"raw"), tmp_path / "a.png")
    assert (tmp_path / "a.png").read_bytes() == b"raw"


def test_save_leaves_no_temp_files(tmp_path):
    shots.save(Page(form()), tmp_path / "a.png")
    assert os.listdir(tmp_path) == ["a.png"]


def test_copy_takes_no_space_but_later_saves_do_not_change_it(tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "u.png"
    shots.save(Page(form(seed=1)), a)
    shots.copy(a, b)
    assert a.stat().st_ino == b.stat().st_ino
    first = b.read_bytes()
    shots.save(Page(form(seed=2)), a)
    assert b.read_bytes() == first != a.read_bytes()
    shots.copy(a, b)                                           # replaces the older copy
    assert b.read_bytes() == a.read_bytes()


def test_copy_when_links_are_not_possible(tmp_path, monkeypatch):
    (tmp_path / "a.png").write_bytes(b"x")
    monkeypatch.setattr(os, "link", lambda *a: (_ for _ in ()).throw(OSError()))
    shots.copy(tmp_path / "a.png", tmp_path / "b.png")
    assert (tmp_path / "b.png").read_bytes() == b"x"


def test_shrink_folder(tmp_path):
    u = tmp_path / "uncertain"
    u.mkdir()
    big = form()
    (tmp_path / "a.png").write_bytes(big)
    (u / "a.png").write_bytes(big)
    (tmp_path / "bad.png").write_bytes(b"broken")
    (u / "a.txt").write_text("note")
    outside = tmp_path.parent / "outside.png"
    outside.write_bytes(big)
    (tmp_path / "link.png").symlink_to(outside)
    os.utime(tmp_path / "a.png", (1000, 1000))
    before, after = shots.shrink_folder(tmp_path)
    assert after < before * 0.4
    assert (tmp_path / "a.png").stat().st_ino == (u / "a.png").stat().st_ino
    assert (tmp_path / "a.png").stat().st_mtime == 1000
    assert (tmp_path / "bad.png").read_bytes() == b"broken" and (u / "a.txt").read_text() == "note"
    assert outside.read_bytes() == big and (tmp_path / "link.png").is_symlink()
    assert shots.shrink_folder(tmp_path) == (after, after)     # safe to run again


def test_two_saves_at_once_leave_a_whole_picture(tmp_path):
    pics = [form(seed=i, h=400) for i in range(6)]
    ts = [threading.Thread(target=shots.save, args=(Page(p), tmp_path / "a.png")) for p in pics]
    [t.start() for t in ts]
    [t.join() for t in ts]
    Image.open(tmp_path / "a.png").load()
    assert os.listdir(tmp_path) == ["a.png"]


def test_every_applier_saves_through_here():
    from pathlib import Path
    for f in ("apply", "ashby", "lever"):
        assert "page.screenshot(" not in Path(f"src/{f}.py").read_text()
