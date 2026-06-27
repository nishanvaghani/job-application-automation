"""Append every handled application to an Excel file (applications.xlsx).

Columns: Date Applied, Time Applied, Company, Position, Location, Job URL,
Status, Listed (posted), Detail. One row per job we attempt, so it doubles as
an audit log. Written incrementally so a crash mid-run still leaves a record.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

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


def log_application(
    path: Path, job: "Job", status: str, applied_dt: datetime, detail: str = ""
) -> None:
    try:
        from openpyxl import Workbook, load_workbook
    except ImportError:
        print("  ! openpyxl not installed — skipping Excel log (pip install openpyxl)")
        return

    if path.exists():
        wb = load_workbook(path)
        ws = wb.active
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = "Applications"
        ws.append(HEADERS)

    posted = job.posted_at.strftime("%Y-%m-%d %H:%M") if job.posted_at else ""
    ws.append(
        [
            applied_dt.strftime("%Y-%m-%d"),
            applied_dt.strftime("%H:%M:%S"),
            job.company_name or job.company,
            job.title,
            job.location,
            job.url,
            status,
            posted,
            detail,
        ]
    )

    try:
        wb.save(path)
    except PermissionError:
        print(f"  ! couldn't save {path.name} — is it open in Excel? (row not logged)")
