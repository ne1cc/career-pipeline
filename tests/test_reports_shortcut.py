"""Tests for `cockpit reports` shortcut to open the latest ingest Job_Report_*.xlsx folder."""

from __future__ import annotations

import os
from pathlib import Path

from typer.testing import CliRunner

from cockpit import cli, macos


def _seed_report(root: Path, month: str, day: str, name: str, mtime: float) -> Path:
    folder = root / "jobspy" / "scraped jobs" / "results" / month / day
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / name
    report.write_bytes(b"xlsx-stub")
    os.utime(report, (mtime, mtime))
    return report


def test_reports_opens_folder_of_newest_job_report(tmp_path, monkeypatch):
    _seed_report(
        tmp_path, "2026_11", "2026_11_30", "Job_Report_2026_11_30.xlsx", 1000.0
    )
    newest = _seed_report(
        tmp_path, "2026_12", "2026_12_01", "Job_Report_2026_12_02.xlsx", 2000.0
    )

    opened: list[Path] = []
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        macos, "open_file", lambda path, app=None: opened.append(Path(path))
    )

    result = CliRunner().invoke(cli.app, ["reports"])

    assert result.exit_code == 0, result.output
    assert opened == [newest.parent]
    assert "Job_Report_2026_12_02.xlsx" in result.output


def test_reports_open_flag_opens_workbook_directly(tmp_path, monkeypatch):
    newest = _seed_report(
        tmp_path, "2026_12", "2026_12_01", "Job_Report_2026_12_02.xlsx", 2000.0
    )

    opened: list[Path] = []
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        macos, "open_file", lambda path, app=None: opened.append(Path(path))
    )

    result = CliRunner().invoke(cli.app, ["reports", "--open"])

    assert result.exit_code == 0, result.output
    assert opened == [newest]


def test_reports_date_argument_resolves_specific_day(tmp_path, monkeypatch):
    older = _seed_report(
        tmp_path, "2026_11", "2026_11_30", "Job_Report_2026_11_30.xlsx", 1000.0
    )
    _seed_report(
        tmp_path, "2026_12", "2026_12_01", "Job_Report_2026_12_02.xlsx", 2000.0
    )

    opened: list[Path] = []
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        macos, "open_file", lambda path, app=None: opened.append(Path(path))
    )

    result = CliRunner().invoke(cli.app, ["reports", "2026_11_30"])

    assert result.exit_code == 0, result.output
    assert opened == [older.parent]


def test_reports_missing_results_root_exits_nonzero(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    result = CliRunner().invoke(cli.app, ["reports"])
    assert result.exit_code == 1
