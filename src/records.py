"""A generic, thread-safe JSON-backed list of dict records with add/update/delete.

Used by the dashboard for the two purely-manual trackers where there's no ATS
data to derive from — the user is the source of truth: Interviews
(config/interviews.json) and the Visa/sponsorship timeline
(config/visa_timeline.json). Same atomic-write pattern as learned.py so
concurrent dashboard requests (ThreadingHTTPServer) can't corrupt the file.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from .json_store import JsonStore


class RecordStore(JsonStore):
    # ------------------------------------------------------------------- CRUD
    def list(self) -> list[dict]:
        with self._lock:
            self._load()
            return [dict(it) for it in reversed(self._data)]  # newest first

    def add(self, fields: dict) -> dict | None:
        """The new record, or None if it could not be saved."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rec = {"id": uuid.uuid4().hex[:12], "created_at": now, "updated_at": now, **fields}
        with self._writing():
            if not self._ready():
                return None
            self._data.append(rec)
            self._write()
        return rec

    def update(self, rec_id: str, fields: dict) -> bool:
        with self._writing():
            if not self._ready():
                return False
            for it in self._data:
                if it.get("id") == rec_id:
                    it.update(fields)
                    it["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    return self._write()
            return False

    def delete(self, rec_id: str) -> bool:
        with self._writing():
            if not self._ready():
                return False
            before = len(self._data)
            self._data = [it for it in self._data if it.get("id") != rec_id]
            if len(self._data) != before:
                return self._write()
            return False
