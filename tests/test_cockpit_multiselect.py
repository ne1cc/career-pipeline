from __future__ import annotations

import asyncio
from pathlib import Path

import pandas as pd
import pytest
from cockpit import db, macos, tui
from cockpit.tui import CockpitTable, FunnelModal, JobCockpitApp

COMPANIES = ["Stripe", "Acme", "Globex", "Initech", "Hooli"]


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    path = tmp_path / "funnel.duckdb"
    rows = [
        {
            "id": str(i),
            "site": "linkedin",
            "title": "Software Engineer I",
            "company": c,
            "location": "Seattle, WA",
            "job_url": f"https://example.com/{c.lower()}",
            "job_url_direct": None,
            "description": "We use FastAPI and Docker.",
            "date_posted": "2026-10-01",
        }
        for i, c in enumerate(COMPANIES)
    ]
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))
    return path


@pytest.fixture
def opened(monkeypatch) -> list[tuple[str, bool]]:
    urls: list[tuple[str, bool]] = []
    monkeypatch.setattr(macos, "open_url", lambda url, background=False: urls.append((url, background)))
    monkeypatch.setattr(macos, "copy_resume_path", lambda p: None)
    return urls


def _app(db_path: Path, tmp_path: Path) -> JobCockpitApp:
    return JobCockpitApp(
        db_path,
        export_dir=tmp_path / "dossiers",
        career_ops_root=tmp_path / "career_ops",
        generate=lambda p, m: "# Dossier\n",
    )


def test_cmd_click_and_shift_click_multiselect(db_path, tmp_path, opened, monkeypatch):
    monkeypatch.setattr(tui, "ALT_CLICK_SELECTS_RANGE", False)

    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            # Cmd-click row 0 (already cursor row) toggles mark without opening browser
            await pilot.click(CockpitTable, offset=(5, 1), meta=True)
            await pilot.click(CockpitTable, offset=(5, 4), meta=True)
            await pilot.pause()
            assert app.marked == {app.rows[0]["dedup_key"], app.rows[3]["dedup_key"]}
            assert opened == []

            # Plain click on row 1 clears marks and sets anchor to row 1
            await pilot.click(CockpitTable, offset=(5, 2))
            await pilot.pause()
            assert app.marked == set()

            # Shift-click on row 3 selects rows 1..3
            await pilot.click(CockpitTable, offset=(5, 4), shift=True)
            await pilot.pause()
            assert app.marked == {r["dedup_key"] for r in app.rows[1:4]}
            assert opened == []

    asyncio.run(drive())


def test_visual_mode_save_and_mark_batch(db_path, tmp_path):
    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            await pilot.press("V", "j", "b")  # save rows 0..1
            await pilot.pause()
            assert app.marked == set()
            assert app._visual_mode is False
            with db.session(db_path) as con:
                assert sum(1 for r in db.fetch_jobs(con) if r.get("is_saved")) == 2

            await pilot.press("V", "j", "a")  # mark rows 0..1 as APPLIED
            await pilot.pause()
            assert app.marked == set()
            with db.session(db_path) as con:
                assert len(db.fetch_jobs(con, "APPLIED")) == 2

    asyncio.run(drive())


def test_visual_mode_V_selects_with_jk_and_runs_batch_open_and_dismiss(db_path, tmp_path, opened):
    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            await pilot.press("j", "V")  # enter visual mode on row 1
            await pilot.pause()
            assert not isinstance(app.screen, FunnelModal)
            assert app._visual_mode is True
            assert app.marked == {app.rows[1]["dedup_key"]}

            await pilot.press("j", "j")  # extend to rows 1..3
            await pilot.pause()
            assert app.marked == {r["dedup_key"] for r in app.rows[1:4]}

            await pilot.press("k")  # shrink back to rows 1..2
            await pilot.pause()
            assert app.marked == {r["dedup_key"] for r in app.rows[1:3]}

            await pilot.press("o")  # open all selected in background tabs
            await pilot.pause()
            assert len(opened) == 2
            assert all(bg for _, bg in opened)
            assert app._visual_mode is False

            expected_dismissed = {app.rows[1]["company"], app.rows[2]["company"]}
            await pilot.press("x")  # dismiss all selected
            await pilot.pause()
            with db.session(db_path) as con:
                dismissed = {r["company"] for r in db.fetch_jobs(con, "DISMISSED")}
            assert dismissed == expected_dismissed

    asyncio.run(drive())


def test_visual_mode_creates_dossiers_with_M(db_path, tmp_path):
    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            await pilot.press("V", "j", "M")
            await pilot.pause()
            assert app.marked == set()
            with db.session(db_path) as con:
                saved = [r for r in db.fetch_jobs(con) if r.get("is_saved")]
            assert len(saved) == 2

    asyncio.run(drive())


def test_shift_arrow_keys_select_range(db_path, tmp_path):
    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            await pilot.press("shift+down", "shift+down")
            await pilot.pause()
            assert app.marked == {r["dedup_key"] for r in app.rows[:3]}
            await pilot.press("shift+up")
            await pilot.pause()
            assert app.marked == {r["dedup_key"] for r in app.rows[:2]}
            await pilot.press("escape")
            await pilot.pause()
            assert app.marked == set()

    asyncio.run(drive())


def test_ctrl_click_keeps_the_starting_row_and_o_opens_the_selection(db_path, tmp_path, opened):
    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            await pilot.click(CockpitTable, offset=(5, 2))  # plain click row 1
            await pilot.click(CockpitTable, offset=(5, 4), control=True)  # add row 3
            await pilot.pause()
            assert app.marked == {app.rows[1]["dedup_key"], app.rows[3]["dedup_key"]}
            expected = [app._apply_target(app.rows[i]) for i in (1, 3)]

            await pilot.press("o")
            await pilot.pause()
            assert [url for url, _ in opened] == expected

    asyncio.run(drive())


def test_alt_click_selects_a_range_where_the_terminal_keeps_shift_click(db_path, tmp_path, monkeypatch):
    monkeypatch.setattr(tui, "ALT_CLICK_SELECTS_RANGE", True)

    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test() as pilot:
            await pilot.click(CockpitTable, offset=(5, 2))
            await pilot.click(CockpitTable, offset=(5, 4), meta=True)  # terminals report Alt as meta
            await pilot.pause()
            assert app.marked == {r["dedup_key"] for r in app.rows[1:4]}

    asyncio.run(drive())
