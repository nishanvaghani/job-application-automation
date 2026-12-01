"""A generic, thread-safe JSON-backed list of dict records with add/update/delete.

Used by the dashboard for the two purely-manual trackers where there's no ATS
data to derive from — the user is the source of truth: Interviews
(config/interviews.json) and the Visa/sponsorship timeline
(config/visa_timeline.json). Same atomic-write pattern as learned.py so
concurrent dashboard requests (ThreadingHTTPServer) can't corrupt the file.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


class RecordStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._mtime = 0.0
        self._load()

    # ------------------------------------------------------------------ file io
    def _load(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self._items = []
            self._mtime = 0.0
            return
        if mtime == self._mtime and self._items:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._items = data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001 — corrupt/empty file -> start fresh
            self._items = []
        self._mtime = mtime

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self._items, indent=2, ensure_ascii=False))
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

    # ------------------------------------------------------------------- CRUD
    def list(self) -> list[dict]:
        with self._lock:
            self._load()
            return [dict(it) for it in reversed(self._items)]  # newest first

    def add(self, fields: dict) -> dict:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rec = {"id": uuid.uuid4().hex[:12], "created_at": now, "updated_at": now, **fields}
        with self._lock:
            self._load()
            self._items.append(rec)
            self._write()
        return rec

    def update(self, rec_id: str, fields: dict) -> bool:
        with self._lock:
            self._load()
            for it in self._items:
                if it.get("id") == rec_id:
                    it.update(fields)
                    it["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._write()
                    return True
            return False

    def delete(self, rec_id: str) -> bool:
        with self._lock:
            self._load()
            before = len(self._items)
            self._items = [it for it in self._items if it.get("id") != rec_id]
            if len(self._items) != before:
                self._write()
                return True
            return False
