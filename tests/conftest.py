"""Shared fixtures. Every test runs in a throwaway workspace with a fictional
candidate: nothing here may read or write the real config/, databases or .env,
or reach any host except 127.0.0.1 (a real submit goes to a real employer)."""
from __future__ import annotations

import http.server
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from src.config import Config

PROFILE = {
    "first_name": "Alex", "last_name": "Rivera", "full_name": "Alex Rivera",
    "email": "alex@example.com", "phone": "555-0100", "location_city": "Dallas, TX",
    "linkedin": "https://linkedin.com/in/example", "github": "https://github.com/example",
    "resume_path": "data/resume.pdf",
    "default_cover_letter": "I want to join {company} in the {role} role.",
    "common_answers": {
        "years_of_experience": "6", "degree": "Master's Degree", "current_company": "Example Corp",
        "work_authorization": "Yes", "require_sponsorship": "Yes", "willing_onsite": "Yes",
        "willing_to_relocate": "Yes", "gender": "Male",
        "previously_employed": "I have not previously been employed",
    },
    "skill_years": {"java": 4.8, "python": 2, "sql": 6, "javascript": 6, "aws": 6, "react": 4.8},
}


@pytest.fixture(autouse=True)
def _no_outside_world(monkeypatch):
    for var in ("AUTO_SUBMIT", "HEADLESS", "BROWSER_CHANNEL", "APPLY_CONCURRENCY",
                "GMAIL_USER", "GMAIL_APP_PASSWORD", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                "PUTER_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("EXT_TOKEN", "test-token")
    real = socket.socket.connect

    def guarded(self, addr):
        if isinstance(addr, tuple) and addr[0] not in ("127.0.0.1", "localhost", "::1"):
            raise OSError(f"tests may not reach {addr[0]}")
        return real(self, addr)
    monkeypatch.setattr(socket.socket, "connect", guarded)


class FakeLLM:
    """Stands in for src.llm.LLM. `replies` maps a question to (answer, source)."""
    puter_enabled = False
    relevance_filter = False

    def __init__(self, replies=None, default=("", "fallback")):
        self.replies, self.default = replies or {}, default
        self.last_source, self.asked = "", []

    def answer(self, q):
        self.asked.append(q)
        out, self.last_source = self.replies.get(q.question, self.default)
        return out

    def match_similar_question(self, question, candidates):
        return None


@pytest.fixture
def cfg(tmp_path):
    for d in ("config", "data", "screenshots"):
        (tmp_path / d).mkdir()
    (tmp_path / "data" / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
    (tmp_path / "config" / "answer_bank.yaml").write_text("[]")
    return Config(settings={"auto_submit": True, "headless": True, "browser_channel": "",
                            "apply_concurrency": 1, "dedup_window_days": 15},
                  profile=json.loads(json.dumps(PROFILE)), boards=[], puter_token="",
                  puter_base_url="", root=tmp_path)


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def qa(cfg, llm):
    from src.answer_bank import AnswerBank
    from src.learned import LearnedAnswers
    from src.pending import PendingQuestions
    from src.question_answerer import QuestionAnswerer
    from src.uncertain import SkippedQuestions
    c = cfg.root / "config"
    flagged = []
    q = QuestionAnswerer(cfg, llm, LearnedAnswers(c / "learned_answers.json"),
                         PendingQuestions(c / "pending_questions.json"),
                         AnswerBank(c / "answer_bank.yaml"), SkippedQuestions(c / "skipped_review.json"),
                         flag_guess_cb=lambda question, note, **k: flagged.append(question))
    q.flagged = flagged
    return q


@pytest.fixture
def site():
    """A local fake job board: site.pages[path] = html; POST /submit is counted."""
    s = SimpleNamespace(pages={}, submits=[])

    class H(http.server.BaseHTTPRequestHandler):
        def _reply(self, code, body, ctype="text/html; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):  # noqa: N802
            page = s.pages.get(self.path.split("?")[0])
            self._reply(200 if page else 404, page or "gone")

        def do_POST(self):  # noqa: N802
            s.submits.append(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            self._reply(200, "{}", "application/json")

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    s.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield s
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def fast(monkeypatch):
    """Cap the bot's fixed waits so a full apply takes seconds, not minutes."""
    from playwright.sync_api import Page
    real = Page.wait_for_timeout
    monkeypatch.setattr(Page, "wait_for_timeout", lambda self, ms: real(self, min(ms, 25)))


@pytest.fixture
def engine_cls(monkeypatch):
    """Engine with its background scan / Gmail threads switched off."""
    from src import dashboard
    monkeypatch.setattr(dashboard.Engine, "_refresher", lambda self: None)
    monkeypatch.setattr(dashboard.Engine, "_reality_refresher", lambda self: None)
    return dashboard.Engine


@pytest.fixture
def dash(cfg, llm, engine_cls, monkeypatch):
    """The real dashboard HTTP server on a free port, with no apply workers."""
    from src import dashboard
    monkeypatch.setattr(engine_cls, "_worker", lambda self: None)
    made = {}

    class E(engine_cls):
        def __init__(self, *a):
            super().__init__(*a)
            made["engine"] = self
    monkeypatch.setattr(dashboard, "Engine", E)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(target=dashboard.serve, args=(cfg, llm, port), daemon=True).start()

    def call(path, body=None, headers=None, method=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Content-Type": "application/json"} if data is not None else {}
        h.update(headers or {})
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                     headers={k: v for k, v in h.items() if v is not None},
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                out = r.read()
                return r.status, (json.loads(out) if "json" in r.headers["Content-Type"] else out.decode())
        except urllib.error.HTTPError as e:
            return e.code, None
    for _ in range(100):
        try:
            call("/api/ext/ping")
            break
        except OSError:
            time.sleep(0.05)
    return SimpleNamespace(call=call, port=port, engine=made["engine"])
