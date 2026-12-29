"""The real thing: a separate process, a real browser, SIGKILL just after Submit."""
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.discover import Job
from src.main import apply_once
from src.tracker import Tracker
from tests.integration.test_submit_flow import ATS

ROOT = Path(__file__).resolve().parents[2]
CHILD = """
import json, sys
from pathlib import Path
from src.apply import applier_for
from src.config import Config
from src.discover import Job
from src.main import apply_once
from src.tracker import Tracker
from tests.conftest import FakeLLM
a = json.loads(sys.argv[1])
root = Path(a["root"])
cfg = Config(settings=a["settings"], profile=a["profile"], boards=[], puter_token="", puter_base_url="", root=root)
job = Job(**a["job"])
apply_once(Tracker(root / "applied.sqlite3"), job, lambda: applier_for(job, cfg, FakeLLM()).apply(job))
"""


@pytest.mark.parametrize("ats", list(ATS))
def test_killed_after_submit_is_never_sent_twice(cfg, site, ats):
    site.pages["/apply"] = ATS[ats][1]("silent")      # it never learns the result by itself
    fields = dict(company="acme", job_id="1", title="Engineer", location="", url=site.url + "/apply",
                  apply_url=site.url + "/apply", ats=ats, company_name="Acme")
    child = subprocess.Popen([sys.executable, "-c", CHILD, json.dumps(
        {"root": str(cfg.root), "settings": cfg.settings, "profile": cfg.profile, "job": fields})],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        end = time.time() + 60
        while not site.submits and child.poll() is None and time.time() < end:
            time.sleep(0.02)
        assert len(site.submits) == 1, child.poll()
        assert child.poll() is None                  # still waiting for a confirmation
        child.send_signal(signal.SIGKILL)
    finally:
        child.kill()
        child.wait()
    job, ran = Job(**fields), []
    t = Tracker(cfg.root / "applied.sqlite3")
    assert t.conn.execute("SELECT status FROM applications").fetchall() == [("submitted_unconfirmed",)]
    assert apply_once(t, job, lambda: ran.append(1) or ("submitted", "ok")) is None and ran == []
    assert t.claim(job)                              # the dead process no longer blocks anyone
    t.close()
