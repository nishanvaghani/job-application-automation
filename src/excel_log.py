"""Append every handled application to an Excel file (applications.xlsx).

Columns: Date Applied, Time Applied, Company, Position, Location, Job URL,
Status, Listed (posted), Detail. One row per job we attempt, so it doubles as
an audit log. Written incrementally so a crash mid-run still leaves a record.

The log is a copy for you to read: applied.sqlite3 is the real record. So a problem
here is printed, never raised, and a damaged log is rebuilt from the database.

    python -m src.excel_log      # rebuild applications.xlsx from the database
"""
from __future__ import annotations

import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from .json_store import folder_lock, replacing

if TYPE_CHECKING:  # type-only; avoids pulling network deps into the logger
    from .discover import Job

HEADERS = [
    "Date Applied",
    "Time Applied",
    "Company",
    "Position",
    "Location",
    "Job URL",
    "Status",
    "Listed (posted)",
    "Detail",
]


def _new_book():
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.title = "Applications"
    wb.active.append(HEADERS)
    return wb


def _add(ws, row: list) -> None:
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    ws.append([ILLEGAL_CHARACTERS_RE.sub("", str(v or "")) or None for v in row])
    # Employer text such as a title "=HYPERLINK(...)" must stay text, not run.
    for cell in ws[ws.max_row]:
        if cell.data_type == "f":
            cell.data_type = "s"


def _save(wb, path: Path) -> None:
    with replacing(path) as tmp:
        wb.save(tmp)


def _keep_damaged(path: Path) -> Path:
    copy = path.with_name(f"{path.name}.damaged-{time.time_ns()}")
    shutil.copy2(path, copy)
    return copy


def _book_from_db(path: Path):
    """-> (workbook with one row per job in the database, their URLs)."""
    db = path.with_name("applied.sqlite3")
    if not db.exists():
        raise FileNotFoundError(f"no {db.name} to rebuild {path.name} from")
    con = sqlite3.connect(db)
    try:
        found = con.execute(
            "SELECT ts, COALESCE(NULLIF(company_name, ''), company), title, location, url, status, detail "
            "FROM applications ORDER BY ts").fetchall()
    finally:
        con.close()
    wb = _new_book()
    for ts, company, title, location, url, status, detail in found:
        when = datetime.fromisoformat(ts).replace(tzinfo=timezone.utc).astimezone()    # stored in UTC
        _add(wb.active, [when.strftime("%Y-%m-%d"), when.strftime("%H:%M:%S"), company, title,
                         location, url, status, "", detail])
    return wb, {r[4] for r in found}


def rebuild(path: Path) -> int:
    """Replace the log with one row per job in the database next to it (its latest
    attempt; the database doesn't keep the listing time). Returns the row count."""
    with folder_lock(path.parent):
        wb, _ = _book_from_db(path)
        _save(wb, path)
        return wb.active.max_row - 1


def _append(path: Path, job: "Job", status: str, applied_dt: datetime, detail: str) -> None:
    from openpyxl import load_workbook
    logged = set()
    if not path.exists():
        wb = _new_book()
    else:
        try:
            wb = load_workbook(path)
        except OSError:                     # can't be read right now: leave it alone
            raise
        except Exception as exc:  # noqa: BLE001 — openpyxl raises many kinds for a damaged file
            print(f"  ⚠ {path.name} is damaged ({exc}); copy kept as {_keep_damaged(path).name}, rebuilding it")
            try:
                wb, logged = _book_from_db(path)
            except (FileNotFoundError, sqlite3.Error):
                wb = _new_book()
    if job.url not in logged:               # callers write the database first
        _add(wb.active, [
            applied_dt.strftime("%Y-%m-%d"), applied_dt.strftime("%H:%M:%S"),
            job.company_name or job.company, job.title, job.location, job.url, status,
            job.posted_at.strftime("%Y-%m-%d %H:%M") if job.posted_at else "", detail])
    _save(wb, path)


def log_application(
    path: Path, job: "Job", status: str, applied_dt: datetime, detail: str = ""
) -> None:
    """Add one row. Never raises: the application was already sent and recorded."""
    try:
        with folder_lock(path.parent):      # the dashboard and a command-line run share this file
            _append(path, job, status, applied_dt, detail)
    except ImportError:
        print("  ! openpyxl not installed — skipping Excel log (pip install openpyxl)")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! couldn't add this row to {path.name} ({exc}). The application itself is recorded; "
              "run `python -m src.excel_log` to rebuild the log.")


if __name__ == "__main__":
    _path = Path(__file__).resolve().parents[1] / "applications.xlsx"
    print(f"{_path.name}: {rebuild(_path)} rows")
