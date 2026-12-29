"""Load settings, profile, secrets, and the company-board list."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    settings: dict
    profile: dict
    boards: list[str]                      # Greenhouse board tokens
    puter_token: str
    puter_base_url: str
    lever_boards: list[str] = field(default_factory=list)   # Lever company tokens
    ashby_boards: list[str] = field(default_factory=list)   # Ashby job-board names
    root: Path = ROOT

    # --- convenience accessors ------------------------------------------------
    @property
    def never_submit(self) -> bool:
        """Hard off switch (the demo workspace sets it). Beats AUTO_SUBMIT, the
        dashboard's submit choice and auto_submit."""
        return bool(self.settings.get("never_submit", False))

    @property
    def auto_submit(self) -> bool:
        if self.never_submit:
            return False
        env = os.environ.get("AUTO_SUBMIT")  # override settings.yaml for a controlled run
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes")
        return bool(self.settings.get("auto_submit", False))

    @property
    def apply_concurrency(self) -> int:
        """How many applications to fill in parallel in the Control Center (each in
        its own Chrome window). Clamped to 1-5. Env override: APPLY_CONCURRENCY=N."""
        env = os.environ.get("APPLY_CONCURRENCY")
        raw = env if env is not None else self.settings.get("apply_concurrency", 3)
        try:
            return max(1, min(5, int(raw)))
        except (TypeError, ValueError):
            return 3

    @property
    def headless(self) -> bool:
        env = os.environ.get("HEADLESS")  # override for cron / no-display runs
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes")
        return bool(self.settings.get("headless", False))

    @property
    def browser_channel(self) -> str:
        """Which browser to drive: 'chrome' = your installed Google Chrome; '' = bundled Chromium."""
        env = os.environ.get("BROWSER_CHANNEL")
        if env is not None:
            return env.strip()
        return str(self.settings.get("browser_channel", "chrome") or "")

    @property
    def resume_path(self) -> Path:
        return self.root / self.profile.get("resume_path", "data/resume.pdf")

    @property
    def cover_letter_path(self) -> Path | None:
        """Optional cover-letter file to upload when a form has a cover-letter
        upload field. None if not configured (so we simply skip the upload)."""
        p = (self.profile.get("cover_letter_path") or "").strip()
        return (self.root / p) if p else None

    # --- email-verification (Greenhouse security code) -------------------------
    @property
    def google_client_id(self) -> str:
        return os.environ.get("GOOGLE_CLIENT_ID", "").strip()

    @property
    def google_client_secret(self) -> str:
        return os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()

    @property
    def gmail_user(self) -> str:
        return os.environ.get("GMAIL_USER", "").strip()

    @property
    def gmail_app_password(self) -> str:
        return os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()

    def verify(self, key: str, default: Any = None) -> Any:
        return self.settings.get("email_verification", {}).get(key, default)

    def llm(self, key: str, default: Any = None) -> Any:
        return self.settings.get("llm", {}).get(key, default)

    def discovery(self, key: str, default: Any = None) -> Any:
        return self.settings.get("discovery", {}).get(key, default)


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Missing config file: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _load_boards(path: Path) -> list[str]:
    if not path.exists():
        return []
    tokens = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()  # drop inline comments
        if line:
            tokens.append(line)
    return tokens


def load_config() -> Config:
    load_dotenv(ROOT / ".env")

    settings = _load_yaml(ROOT / "config" / "settings.yaml")
    profile = _load_yaml(ROOT / "config" / "profile.yaml")
    boards = _load_boards(ROOT / "config" / "company_boards.txt")
    lever_boards = _load_boards(ROOT / "config" / "lever_boards.txt")
    ashby_boards = _load_boards(ROOT / "config" / "ashby_boards.txt")

    # Fall back to the shell user email if the profile leaves it blank.
    if not profile.get("email"):
        profile["email"] = os.environ.get("USER_EMAIL", "")

    token = os.environ.get("PUTER_TOKEN", "").strip()
    base_url = os.environ.get(
        "PUTER_BASE_URL", "https://api.puter.com/puterai/openai/v1/"
    ).strip()

    return Config(
        settings=settings,
        profile=profile,
        boards=boards,
        lever_boards=lever_boards,
        ashby_boards=ashby_boards,
        puter_token=token,
        puter_base_url=base_url,
    )
