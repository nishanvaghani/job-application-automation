"""Sends a held application a few seconds after you answered its last open question, so
"Ready to send" needs no second click. The wait is there for the Undo button.

Nothing here is kept over a restart: an application whose wait was cut short simply
stays under "Ready to send". The on/off switch is stored in config/auto_send.json."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from .json_store import JsonStore

DELAY = 10.0


class AutoSend(JsonStore):
    """ready_ids() -> ids that may go out now; send(id) -> {ok, error?}."""
    kind = dict

    def __init__(self, path: Path, ready_ids, send):
        super().__init__(path)
        self.delay = DELAY
        self._ready_ids, self._send = ready_ids, send
        self._due: dict[str, tuple[float, bool]] = {}       # id -> (when, started by an answer)
        self._due_lock = threading.Lock()
        self.notes: dict[str, str] = {}                     # id -> why it couldn't be sent

    # ------------------------------------------------------------------ the switch
    @property
    def on(self) -> bool:
        """On unless you switched it off. A damaged file counts as off: sending can't be undone."""
        with self._lock:
            self._load()
            return not self._damaged and self._data.get("on", True) is True

    def switch(self, on: bool) -> bool:
        with self._writing():
            if not self._ready():
                return False
            self._data["on"] = on
            ok = self._write()
        if not on:
            with self._due_lock:
                self._due = {k: v for k, v in self._due.items() if not v[1]}
        return ok

    # ------------------------------------------------------------------ waiting ones
    def schedule(self, ids, delay: float | None = None, auto: bool = True) -> list[str]:
        """Send these after the wait. Returns the ones that weren't waiting yet."""
        when = time.monotonic() + (self.delay if delay is None else delay)
        with self._due_lock:
            new = [i for i in dict.fromkeys(ids) if i not in self._due]
            self._due.update({i: (when, auto) for i in new})
        if new:
            t = threading.Timer(max(0.0, when - time.monotonic()), self._fire, (new, when))
            t.daemon = True
            t.start()
        return new

    def undo(self, ids) -> bool:
        with self._due_lock:
            return any([self._due.pop(i, None) for i in ids])

    def waiting(self) -> dict[str, float]:
        """{id: seconds left}."""
        now = time.monotonic()
        with self._due_lock:
            return {i: round(max(0.0, when - now), 1) for i, (when, _) in self._due.items()}

    def _fire(self, ids: list[str], when: float) -> None:
        for ident in ids:
            with self._due_lock:                # undone, or undone and started again
                if self._due.get(ident, (None,))[0] != when:
                    continue
                auto = self._due.pop(ident)[1]
            try:
                # Looked up again: you may have changed the answer or dismissed it meanwhile.
                if (auto and not self.on) or ident not in self._ready_ids():
                    continue
                out = self._send(ident)
            except Exception as exc:  # noqa: BLE001 — it stays under "Ready to send"
                out = {"ok": False, "error": f"Sending failed: {type(exc).__name__}"}
            if out.get("ok"):
                self.notes.pop(ident, None)
            else:
                self.notes[ident] = out.get("error") or "It couldn't be sent."
