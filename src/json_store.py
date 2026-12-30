"""Base for the small JSON files the bot keeps its memory in.

One rule matters here: these files are the user's data. If one can't be read
(half-written, hand-edited badly, merge markers), it is NOT "empty": keep what
was loaded before, copy the damaged file aside, and refuse to write until it can
be read again. Otherwise the next save would replace thousands of answers with one.
One entry of the wrong shape is only left out: the others keep working, and it stays
in the file for you to repair.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:         # Windows: no lock between processes there
    fcntl = None


@contextmanager
def folder_lock(folder: Path):
    """One writer at a time in `folder`, across threads and programs. Locks the
    folder itself, which needs no lock file."""
    if fcntl is None:
        yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                        # also unlocks


def _clear_leftovers(path: Path) -> None:
    """Remove temp files a force-stop left behind for `path`. One under a minute old
    may still be in use."""
    ours = re.compile(re.escape(path.name) + r"\.[a-z0-9_]{8}\.tmp")      # mkstemp's names
    for f in path.parent.iterdir():
        try:
            if ours.fullmatch(f.name) and time.time() - f.stat().st_mtime > 60:
                f.unlink()
        except OSError:
            pass


@contextmanager
def replacing(path: Path):
    """Write the new contents to the temp file this yields; it then takes `path`'s
    place in one step. So a reader never sees half a file, and a crash or a full
    disk leaves the old one."""
    _clear_leftovers(path)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _fits(value, shape) -> bool:
    """Has `value` this shape? A type, a tuple of types, [shape] for a list of them, or
    {field: shape} for a dict, where fields may be missing."""
    if isinstance(shape, list):
        return isinstance(value, list) and all(_fits(v, shape[0]) for v in value)
    if isinstance(shape, dict):
        return isinstance(value, dict) and all(_fits(value[k], s) for k, s in shape.items() if k in value)
    if isinstance(value, float) and not math.isfinite(value):      # json reads NaN, browsers don't
        return False
    if isinstance(value, str) and not value.isascii():
        try:
            value.encode()
        except UnicodeEncodeError:                                  # half an emoji can't be saved
            return False
    return isinstance(value, shape)


class JsonStore:
    """Subclasses set `kind` (list or dict) and, for lists, `item` (the element
    type) and `shape` (its fields, see _fits()). They change `self._data` only inside `with self._writing():` and after
    `if not self._ready(): return False`, then `return self._write()`."""
    kind: type = list
    item: type = dict
    shape: dict = {}

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data = self.kind()
        self._left_out: list = []           # entries of the wrong shape, as they are in the file
        self._stamp: tuple | None = None
        self._damaged = False
        self._load()

    def _load(self) -> None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._data, self._left_out, self._stamp, self._damaged = self.kind(), [], None, False
            return
        except OSError:
            self._damaged = True
            return
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp == self._stamp:
            return
        try:
            text = self.path.read_text(encoding="utf-8")
            data = json.loads(text) if text.strip() else self.kind()
            if not isinstance(data, self.kind) or (
                    self.kind is list and not all(isinstance(it, self.item) for it in data)):
                raise ValueError(f"expected a {self.kind.__name__} of {self.item.__name__}")
            if not text.strip() and self._last_good():
                raise ValueError("the file is empty")
            self._check(data)
        except OSError as exc:              # can't read it right now: try again next time
            self._damaged = True
            print(f"  ⚠ can't read {self.path.name} ({exc}) — not saving to it")
            return
        except ValueError as exc:           # includes bad JSON and bad UTF-8
            self._damaged, self._stamp = True, stamp
            self._keep_copy(st.st_mtime_ns, exc)
            return
        bad = [it for it in data if not _fits(it, self.shape)] if self.shape else []
        if bad:
            data = [it for it in data if _fits(it, self.shape)]
            print(f"  ⚠ {self.path.name}: {len(bad)} damaged entr{'y' if len(bad) == 1 else 'ies'} left out. "
                  "Still in the file, for you to repair.")
        self._data, self._left_out, self._stamp, self._damaged = data, bad, stamp, False

    def _check(self, data) -> None:
        """Raise ValueError if the file as a whole is not usable."""

    def _last_good(self):
        """The contents last saved, for stores that keep a copy."""

    def _keep_copy(self, mtime_ns: int, exc: Exception) -> None:
        copy = self.path.with_name(f"{self.path.name}.bak-damaged-{mtime_ns}")
        try:
            if not copy.exists():
                shutil.copy2(self.path, copy)
            where = f"copy kept as {copy.name}"
        except OSError:
            where = "could not make a copy"
        print(f"  ⚠ {self.path.name} is damaged ({exc}); {where}. "
              "Nothing will be saved to it until it is repaired.")

    @contextmanager
    def _writing(self):
        """Read-change-write as one step. Every apply worker has its own store on
        the same file (and other processes may too), so without this two saves at
        once each write back the list they loaded and one answer is lost."""
        with self._lock, folder_lock(self.path.parent):
            yield

    def _ready(self) -> bool:
        """Load the latest contents; False if saving now would lose data."""
        self._load()
        return not self._damaged

    def _write(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._left_out + self._data if self._left_out else self._data
        try:
            with replacing(self.path) as tmp:
                # Escaped if there are damaged entries: one may hold half an emoji.
                tmp.write_text(json.dumps(data, indent=2, ensure_ascii=bool(self._left_out)), encoding="utf-8")
        except BaseException:
            self._stamp = None              # memory is ahead of the file: reload it
            raise
        try:
            st = self.path.stat()
            self._stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            self._stamp = None
        return True

    def __len__(self) -> int:
        with self._lock:
            self._load()
            return len(self._data)
