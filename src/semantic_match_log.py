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

from datetime import datetime, timezone

from .json_store import JsonStore

MAX_ENTRIES = 1000


class SemanticMatchLog(JsonStore):
    def record(self, question: str, company: str, candidates: list[str],
               matched: bool, matched_question: str = "") -> bool:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "question": question,
            "company": company,
            "num_candidates": len(candidates),
            "matched": matched,
            "matched_question": matched_question if matched else "",
        }
        with self._writing():
            if not self._ready():
                return False
            self._data = [*self._data, entry][-MAX_ENTRIES:]
            return self._write()

    def summary(self) -> dict:
        """Calls made, matches found, hit rate — the numbers that actually
        answer 'how much does this cost / how often does it help'."""
        with self._lock:
            self._load()
            items = list(self._data)
        calls = len(items)
        hits = sum(1 for it in items if it.get("matched"))
        return {
            "calls": calls,
            "matches": hits,
            "no_match": calls - hits,
            "hit_rate": round(hits / calls, 3) if calls else None,
        }
