"""Parse a PDF or DOCX resume into plain text for the LLM context."""
from __future__ import annotations

from pathlib import Path


def parse_resume(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(
            f"Resume not found at {path}. Drop your resume there or fix "
            f"'resume_path' in config/profile.yaml."
        )
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _parse_pdf(path)
    if suffix in (".docx", ".doc"):
        return _parse_docx(path)
    if suffix in (".txt", ".md"):
        return path.read_text(encoding="utf-8", errors="ignore")
    raise ValueError(f"Unsupported resume type: {suffix} (use PDF, DOCX, or TXT).")


def _parse_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = [page.extract_text() or "" for page in reader.pages]
    return _clean("\n".join(pages))


def _parse_docx(path: Path) -> str:
    import docx  # python-docx

    document = docx.Document(str(path))
    return _clean("\n".join(p.text for p in document.paragraphs))


def _clean(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)
