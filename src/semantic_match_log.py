"""Tracks how often the semantic paraphrase-matching fallback (see
QuestionAnswerer.raw_answer -> LLM.match_similar_question) actually fires, and
whether it found a match — so the real LLM-call frequency/hit-rate for this
feature is a measurable fact instead of an estimate. One entry per attempt
(i.e. per time the exact/fuzzy learned-answer lookup missed but at least one
textually-related candidate existed, so the LLM was actually asked). Stored as
human-readable JSON at config/semantic_match_log.json; capped to the most
recent MAX_ENTRIES so this never grows unbounded over months of use.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

MAX_ENTRIES = 1000


class SemanticMatchLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001 — corrupt/missing file -> start fresh
            return []

    def _write(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(items, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def record(self, question: str, company: str, candidates: list[str],
               matched: bool, matched_question: str = "") -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "question": question,
            "company": company,
            "num_candidates": len(candidates),
            "matched": matched,
            "matched_question": matched_question if matched else "",
        }
        with self._lock:
            items = self._load()
            items.append(entry)
            if len(items) > MAX_ENTRIES:
                items = items[-MAX_ENTRIES:]
            self._write(items)

    def summary(self) -> dict:
        """Calls made, matches found, hit rate — the numbers that actually
        answer 'how much does this cost / how often does it help'."""
        items = self._load()
        calls = len(items)
        hits = sum(1 for it in items if it.get("matched"))
        return {
            "calls": calls,
            "matches": hits,
            "no_match": calls - hits,
            "hit_rate": round(hits / calls, 3) if calls else None,
        }
