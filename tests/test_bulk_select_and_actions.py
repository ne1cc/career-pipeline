"""Tests for Cockpit TUI bulk selection (Shift+Up/Down, Visual mode) and batch apply/dossier actions."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pandas as pd
import pytest

from cockpit import db, intel, macos
from cockpit.tui import JobCockpitApp


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    path = tmp_path / "funnel.duckdb"
    rows = [
        {
            "id": str(i),
            "site": "linkedin",
            "title": f"Software Engineer {i}",
            "company": f"Company{i}",
            "location": "Remote",
            "job_url": f"https://example.com/jobs/{i}",
            "job_url_direct": None,
            "description": "Python backend systems",
            "date_posted": "2026-10-01",
        }
        for i in range(1, 5)
    ]
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))
    return path


def test_shift_arrows_highlight_multiple_rows(db_path: Path, tmp_path: Path) -> None:
    app = JobCockpitApp(db_path, export_dir=tmp_path / "dossiers")

    async def drive() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("shift+down", "shift+down")
            await pilot.pause()
            assert len(app.marked) == 3
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.marked) == 0

    asyncio.run(drive())


def test_visual_mode_with_jk_and_arrows_bulk_selects(db_path: Path, tmp_path: Path) -> None:
    app = JobCockpitApp(db_path, export_dir=tmp_path / "dossiers")

    async def drive() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("v")
            assert app.visual_select is True
            assert len(app.marked) == 1
            await pilot.press("j", "down")
            await pilot.pause()
            assert len(app.marked) == 3
            await pilot.press("v")
            assert app.visual_select is False
            assert len(app.marked) == 3
            await pilot.press("k")
            await pilot.pause()
            assert len(app.marked) == 3

    asyncio.run(drive())


def test_batch_open_tabs_save_create_and_open_dossiers(
    db_path: Path, tmp_path: Path, monkeypatch
) -> None:
    export_dir = tmp_path / "dossiers"
    opened_urls: list[tuple[str, bool]] = []
    opened_files: list[Path] = []
    monkeypatch.setattr(
        macos,
        "open_url",
        lambda url, background=False: opened_urls.append((url, background)),
    )
    monkeypatch.setattr(
        macos,
        "open_file",
        lambda path, app=None: opened_files.append(Path(path)),
    )

    app = JobCockpitApp(db_path, export_dir=export_dir)
    monkeypatch.setattr(app, "_kick_intel", lambda: None)

    async def drive() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            # Highlight first 3 rows with Shift+Down.
            await pilot.press("shift+down", "shift+down")
            await pilot.pause()
            assert len(app.marked) == 3

            # `O` opens a background browser tab for every highlighted row.
            await pilot.press("O")
            await pilot.pause()
            assert len(opened_urls) == 3
            assert all(bg is True for _, bg in opened_urls)

            # `b` batch-saves and creates dossier stubs for all 3 highlighted rows.
            targets_before_save = list(app._targets())
            await pilot.press("b")
            await pilot.pause()
            for job in targets_before_save:
                dossier = intel.dossier_path(job, export_dir)
                assert dossier.exists()

            # Switch to SAVED tab (`f` -> VIEWED, `f` -> SAVED), highlight all 3,
            # then open dossiers (`i`), open folders (`X`), and re-queue intel (`I`).
            await pilot.press("f", "f")
            await pilot.pause()
            await pilot.press("shift+down", "shift+down")
            await pilot.pause()
            assert len(app.marked) == 3

            await pilot.press("i")
            await pilot.pause()
            assert len(opened_files) == 3

            await pilot.press("X")
            await pilot.pause()
            assert len(opened_files) == 6

            await pilot.press("I")
            await pilot.pause()
            with db.session(db_path) as con:
                pending = con.execute(
                    "SELECT COUNT(*) FROM jobs_master WHERE intel_status = 'pending'"
                ).fetchone()[0]
            assert pending == 3

    asyncio.run(drive())
