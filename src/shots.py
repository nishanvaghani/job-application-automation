"""Save form screenshots small. A form is mostly text on white, so 128 colours look the
same as millions at about a third of the size, and the file stays an ordinary PNG.

A picture is never lost for this: if shrinking fails or changes it visibly, the
original is kept. Files are always replaced whole, never written into, which is also
what makes it safe for two names to share one picture (see copy)."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
from pathlib import Path

COLOURS = 128
MAX_CHANGE = 3.0        # average change per colour value (0-255) still taken as "the same"


def shrink(raw: bytes) -> bytes:
    """The same picture in fewer bytes, or `raw` itself."""
    try:
        from PIL import Image, ImageChops, ImageStat
        im = Image.open(io.BytesIO(raw))
        if im.format != "PNG" or im.mode == "P":        # P: already done
            return raw
        im = im.convert("RGB")
        out = io.BytesIO()
        im.quantize(COLOURS, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).save(
            out, "PNG", optimize=True)
        small = out.getvalue()
        back = Image.open(io.BytesIO(small)).convert("RGB")
        if (len(small) < len(raw) and back.size == im.size
                and max(ImageStat.Stat(ImageChops.difference(im, back)).mean) <= MAX_CHANGE):
            return small
    except Exception:  # noqa: BLE001 — an application must never fail over its picture
        pass
    return raw


def _put(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name[:80]}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save(page, path: Path) -> None:
    _put(Path(path), shrink(page.screenshot(full_page=True)))


def copy(src: Path, dst: Path) -> None:
    """A second name for the same picture, which takes no extra space."""
    tmp = Path(dst).with_name(f".{Path(dst).name[:80]}.{os.urandom(4).hex()}.tmp")
    try:
        try:
            os.link(src, tmp)
        except OSError:                                  # a disk without links
            shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _space(files: list[Path]) -> int:
    return sum({(s.st_dev, s.st_ino): s.st_size for s in (f.stat() for f in files)}.values())


def shrink_folder(folder: Path) -> tuple[int, int]:
    """Shrink the PNGs already in `folder` and keep identical ones once. Deletes no
    name. Returns the bytes used before and after."""
    files = sorted(f for f in Path(folder).rglob("*.png") if f.is_file() and not f.is_symlink())
    before = _space(files)
    first: dict[str, Path] = {}
    for f in files:
        raw, st = f.read_bytes(), f.stat()
        small = shrink(raw)
        key = hashlib.sha256(raw).hexdigest()
        same = first.setdefault(key, f)
        if same is not f:
            if same.stat().st_ino != st.st_ino:
                copy(same, f)
        elif small != raw:
            _put(f, small)
            os.utime(f, (st.st_atime, st.st_mtime))
    return before, _space(files)


if __name__ == "__main__":
    was, now = shrink_folder(Path(__file__).resolve().parent.parent / "screenshots")
    print(f"screenshots: {was / 1e6:.1f} MB -> {now / 1e6:.1f} MB")
