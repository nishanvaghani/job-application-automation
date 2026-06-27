"""A keyword best-match bank of reusable answers for open-ended (free-text)
application questions — so the bot can answer "Walk us through a P&L you owned",
"Why FP&A?", "Describe a model you built", etc. WITHOUT the AI.

For each free-text question the bot scores every bank entry by how many of its
keywords/phrases appear in the question, picks the HIGHEST-scoring entry, and (if
it clears a small threshold) fills that answer — personalized with {company} and
{role}. Multi-word phrases weigh more than single words, so specific matches win
and unrelated questions fall through (to the cover-letter template, then to the
pending queue).

Entries live in config/answer_bank.yaml:
  - keywords: ["owned a p&l", "primary finance person", "business unit", "p&l"]
    answer: "At {company} I'd bring ..."   # {company} / {role} filled per application
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9& ]", " ", (s or "").lower())).strip()


class AnswerBank:
    """Score a question against config/answer_bank.yaml and return the best answer."""

    def __init__(self, path: Path, threshold: int = 2):
        self.path = Path(path)
        self.threshold = threshold          # min phrase-weighted score to accept a match
        self.entries: list[tuple[list[str], str]] = []
        self._mtime = 0.0
        self._load()

    def _load(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self.entries = []
            return
        if mtime == self._mtime and self.entries:
            return
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or []
        except Exception:  # noqa: BLE001 — bad/empty file -> bank just stays off
            data = []
        out: list[tuple[list[str], str]] = []
        for e in data if isinstance(data, list) else []:
            kws = [_norm(k) for k in (e.get("keywords") or []) if _norm(k)]
            ans = str(e.get("answer") or "").strip()
            if kws and ans:
                out.append((kws, ans))
        self.entries = out
        self._mtime = mtime

    def best(self, question: str, company: str = "", role: str = "") -> str | None:
        """Highest keyword-overlap answer for this question, or None if nothing
        clears the threshold. Phrases (multi-word keywords) weigh more than words."""
        self._load()
        q = _norm(question)
        if not q or not self.entries:
            return None
        best_ans, best_score = None, 0
        for kws, ans in self.entries:
            score = sum(len(kw.split()) for kw in kws if kw in q)
            if score > best_score:
                best_score, best_ans = score, ans
        if best_ans is None or best_score < self.threshold:
            return None
        out = best_ans.replace("{company}", company or "your company")
        out = out.replace("{role}", role or "this role")
        return " ".join(out.split())

    def __len__(self) -> int:
        self._load()
        return len(self.entries)
