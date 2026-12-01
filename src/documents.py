"""Resume / cover-letter file registry for the dashboard's Assets views.

There's no ATS data for "which resume version did I use" — so instead of a
purely-manual list (empty on day one), this scans the filesystem for files
that already exist (cfg.root and cfg.root/"data": resume*.pdf/.docx,
"cover letter"*.pdf/.docx) and merges in a small user-editable annotation
(tag / notes / active flag) keyed by filename. Annotations live in
config/resume_notes.json and config/cover_letter_notes.json — same
atomic-write pattern as learned.py.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

_EXTS = (".pdf", ".docx", ".doc")
_KIND_PATTERNS = {
    "resume": re.compile(r"resume|cv\b", re.IGNORECASE),
    "cover_letter": re.compile(r"cover[\s_-]*letter", re.IGNORECASE),
}


class _Annotations:
    """Keyed (by filename) JSON dict store: {filename: {tag, notes, active}}."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data: dict = {}
        self._mtime = 0.0
        self._load()

    def _load(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self._data = {}
            self._mtime = 0.0
            return
        if mtime == self._mtime and self._data:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._data = data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            self._data = {}
        self._mtime = mtime

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self._data, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    def get(self, filename: str) -> dict:
        with self._lock:
            self._load()
            return dict(self._data.get(filename, {}))

    def set(self, filename: str, fields: dict) -> None:
        with self._lock:
            self._load()
            entry = self._data.setdefault(filename, {})
            entry.update(fields)
            entry["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._write()


class DocumentRegistry:
    def __init__(self, cfg):
        self.cfg = cfg
        self.scan_dirs = [cfg.root, cfg.root / "data"]
        self._notes = {
            "resume": _Annotations(cfg.root / "config" / "resume_notes.json"),
            "cover_letter": _Annotations(cfg.root / "config" / "cover_letter_notes.json"),
        }

    def _configured_path(self, kind: str) -> Path | None:
        """The ONE file profile.yaml actually tells the bot to upload — authoritative,
        independent of filename. A resume/cover letter with an unmatched filename
        (no "resume"/"cover letter" in it) would otherwise never show up here."""
        if kind == "resume":
            return self.cfg.resume_path
        if kind == "cover_letter":
            return self.cfg.cover_letter_path
        return None

    def _scan(self, kind: str) -> list[Path]:
        pat = _KIND_PATTERNS[kind]
        out: list[Path] = []
        for d in self.scan_dirs:
            if not d.is_dir():
                continue
            for f in d.iterdir():
                if f.is_file() and f.suffix.lower() in _EXTS and pat.search(f.name):
                    out.append(f)
        configured = self._configured_path(kind)
        if configured and configured.is_file() and configured.resolve() not in {p.resolve() for p in out}:
            out.append(configured)
        return out

    def list(self, kind: str) -> list[dict]:
        notes = self._notes.get(kind)
        if notes is None:
            return []
        configured = self._configured_path(kind)
        configured_resolved = configured.resolve() if configured and configured.is_file() else None
        out = []
        for f in self._scan(kind):
            st = f.stat()
            ann = notes.get(f.name)
            out.append({
                "filename": f.name,
                "path": str(f),
                "size": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
                "tag": ann.get("tag", ""),
                "notes": ann.get("notes", ""),
                "active": bool(ann.get("active", False)),
                "in_use": configured_resolved is not None and f.resolve() == configured_resolved,
            })
        out.sort(key=lambda d: (not d["in_use"], not d["active"], d["filename"].lower()))
        return out

    def annotate(self, kind: str, filename: str, fields: dict) -> bool:
        notes = self._notes.get(kind)
        if notes is None:
            return False
        # "active" is exclusive — setting one file active clears the others of this kind.
        if fields.get("active"):
            for f in self._scan(kind):
                if f.name != filename:
                    notes.set(f.name, {"active": False})
        notes.set(filename, fields)
        return True
