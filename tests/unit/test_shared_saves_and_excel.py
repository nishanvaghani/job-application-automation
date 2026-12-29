"""Several writers on one JSON file, and spreadsheet text that looks like a formula."""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import openpyxl

from src.discover import Job
from src.excel_log import log_application
from src.learned import LearnedAnswers
from src.pending import PendingQuestions

ROOT = Path(__file__).resolve().parents[2]


def test_parallel_workers_lose_no_answers(tmp_path):
    p = tmp_path / "l.json"
    stores = [LearnedAnswers(p) for _ in range(5)]

    def work(i):
        return [stores[i].save(f"{'abcde'[i] * 5} {'fghijklmnopqrstuvwxy'[k] * 5}", "a") for k in range(20)]
    with ThreadPoolExecutor(5) as ex:
        assert all(all(r) for r in ex.map(work, range(5)))
    assert len(LearnedAnswers(p).all()) == 100
    assert [f.name for f in tmp_path.iterdir()] == ["l.json"]


def test_separate_processes_lose_no_questions(tmp_path):
    p = tmp_path / "p.json"
    code = ("import sys; from src.pending import PendingQuestions as P; s=P(sys.argv[1])\n"
            "for k in range(25): assert s.add(sys.argv[2]*6+' '+'abcdefghijklmnopqrstuvwxyz'[k]*6)")
    ps = [subprocess.Popen([sys.executable, "-c", code, str(p), c], cwd=ROOT) for c in "xyz"]
    assert [x.wait(30) for x in ps] == [0, 0, 0]
    assert len(PendingQuestions(p).list()) == 75


def test_formula_like_text_stays_text(tmp_path):
    p = tmp_path / "a.xlsx"
    evil = '=HYPERLINK("http://evil","x")'
    for i in range(2):      # the second save re-reads the first row
        log_application(p, Job(company="c", job_id=str(i), title=evil, location="+1", url="u", company_name="=1+1"),
                        "submitted", datetime.now(), "=2+2")
    rows = list(openpyxl.load_workbook(p).active.iter_rows(min_row=2))
    assert len(rows) == 2 and all(r[3].value == evil for r in rows)
    assert not [c.value for r in rows for c in r if c.data_type == "f"]
