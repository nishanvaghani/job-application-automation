"""applications.xlsx must survive two programs, a kill, a full disk and odd text,
and a problem with it must never make a sent application look failed."""
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pytest

from src import excel_log
from src.discover import Job
from src.excel_log import HEADERS, log_application
from src.tracker import Tracker

ROOT = Path(__file__).resolve().parents[2]


def job(i, title="Dev"):
    return Job(company="acme", job_id=str(i), title=title, location="Dallas",
               url=f"https://job-boards.greenhouse.io/acme/jobs/{i}", company_name="Acme Inc")


def rows(path):
    return list(openpyxl.load_workbook(path).active.iter_rows(min_row=2, values_only=True))


def test_two_programs_lose_no_rows(tmp_path):
    p = tmp_path / "applications.xlsx"
    code = ("import sys; from pathlib import Path; from datetime import datetime\n"
            "from src.discover import Job; from src.excel_log import log_application\n"
            "for i in range(20): log_application(Path(sys.argv[1]), Job(company='c', job_id=str(i),"
            " title=sys.argv[2]+str(i), location='', url='u', company_name='c'), 'submitted', datetime.now())")
    ps = [subprocess.Popen([sys.executable, "-c", code, str(p), w], cwd=ROOT) for w in "ab"]
    assert [x.wait(60) for x in ps] == [0, 0]
    assert len({r[3] for r in rows(p)}) == 40
    assert [f.name for f in tmp_path.iterdir()] == ["applications.xlsx"]


def test_a_save_cut_short_leaves_the_old_file(tmp_path, monkeypatch, capsys):
    p = tmp_path / "applications.xlsx"
    log_application(p, job(1), "submitted", datetime.now())

    def full_disk(self, filename):
        Path(filename).write_bytes(b"PK half")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(openpyxl.Workbook, "save", full_disk)
    log_application(p, job(2), "submitted", datetime.now())      # must not raise
    monkeypatch.undo()
    assert len(rows(p)) == 1 and [f.name for f in tmp_path.iterdir()] == ["applications.xlsx"]
    assert "No space left" in capsys.readouterr().out


@pytest.mark.parametrize("junk", [b"", b"PK half a file"])
def test_damaged_file_is_kept_and_rebuilt_from_the_database(tmp_path, junk):
    p = tmp_path / "applications.xlsx"
    p.write_bytes(junk)
    t = Tracker(tmp_path / "applied.sqlite3")
    for i in (1, 2):
        t.record(job(i), "submitted", "ok")
    log_application(p, job(2), "submitted", datetime.now())      # already in the database
    assert sorted(r[5][-1] for r in rows(p)) == ["1", "2"]
    kept = [f for f in tmp_path.iterdir() if "damaged" in f.name]
    assert len(kept) == 1 and kept[0].read_bytes() == junk


def test_damaged_file_without_a_database_starts_again(tmp_path):
    p = tmp_path / "applications.xlsx"
    p.write_bytes(b"junk")
    log_application(p, job(1), "submitted", datetime.now())
    assert len(rows(p)) == 1
    assert not (tmp_path / "applied.sqlite3").exists()


def test_rebuild_columns_and_local_time(tmp_path):
    t = Tracker(tmp_path / "applied.sqlite3")
    t.record(job(1, "=1+1"), "submitted", "sent")
    t.conn.execute("UPDATE applications SET ts='2026-09-14 12:27:50'")
    t.conn.commit()
    p = tmp_path / "applications.xlsx"
    assert excel_log.rebuild(p) == 1
    ws = openpyxl.load_workbook(p).active
    assert [c.value for c in ws[1]] == HEADERS
    when = datetime(2026, 9, 14, 12, 27, 50, tzinfo=timezone.utc).astimezone()
    assert [c.value for c in ws[2]] == [
        when.strftime("%Y-%m-%d"), when.strftime("%H:%M:%S"), "Acme Inc", "=1+1", "Dallas",
        "https://job-boards.greenhouse.io/acme/jobs/1", "submitted", None, "sent"]
    assert ws[2][3].data_type == "s"


def test_rebuild_without_a_database_keeps_the_file(tmp_path):
    p = tmp_path / "applications.xlsx"
    log_application(p, job(1), "submitted", datetime.now())
    with pytest.raises(FileNotFoundError):
        excel_log.rebuild(p)
    assert len(rows(p)) == 1


def test_control_characters_do_not_lose_the_row(tmp_path):
    p = tmp_path / "applications.xlsx"
    log_application(p, job(1, "De\x00v\x0b"), "submitted", datetime.now(), "a\x1bb")
    assert rows(p)[0][3] == "Dev" and rows(p)[0][8] == "ab"
