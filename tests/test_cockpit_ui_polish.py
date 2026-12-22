from __future__ import annotations

import asyncio
from pathlib import Path

import pandas as pd
import pytest

from cockpit import db
from cockpit.tui import TABS, CockpitTable, HelpModal, JobCockpitApp, TabBar


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Seed a small DuckDB with varied fit, score, match, and status values."""
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    path = tmp_path / "ui_polish.duckdb"
    rows = [
        {
            "id": "1",
            "site": "linkedin",
            "title": "Software Engineer, Platform",
            "company": "Stripe",
            "location": "Seattle, WA",
            "job_url": "https://example.com/1",
            "job_url_direct": None,
            "description": "Python FastAPI Docker Kubernetes backend systems " * 10,
            "date_posted": "2026-12-16",
        },
        {
            "id": "2",
            "site": "lever",
            "title": "Analytics Engineer",
            "company": "Figma",
            "location": "Remote",
            "job_url": "https://example.com/2",
            "job_url_direct": None,
            "description": "SQL dbt analytics models " * 10,
            "date_posted": "2026-12-15",
        },
    ]
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))
        con.execute(
            "UPDATE jobs_master SET priority_score = 92, fit_score = 4.6, match_score = 86 "
            "WHERE company = 'Stripe'"
        )
        con.execute(
            "UPDATE jobs_master SET priority_score = 62, fit_score = 2.4, match_score = 44, "
            "status = 'APPLIED' WHERE company = 'Figma'"
        )
    return path


def _app(db_path: Path, tmp_path: Path) -> JobCockpitApp:
    app = JobCockpitApp(
        db_path,
        export_dir=tmp_path / "dossiers",
        career_ops_root=tmp_path / "career_ops",
        generate=lambda p, m: "# Dossier\n",
    )
    app._kick_intel = lambda: None  # never invoke a live LLM in UI tests
    return app


def test_semantic_cell_styles_preserve_raw_cell_values(db_path: Path, tmp_path: Path) -> None:
    """Semantic foreground styles are stored on CockpitTable.cell_styles without mutating cell strings."""

    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test(size=(160, 40)) as pilot:
            app.tab_idx = TABS.index(None)
            app._reload(0)
            await pilot.pause()

            table = app.query_one(CockpitTable)
            stripe = next(r for r in app.rows if r["company"] == "Stripe")
            figma = next(r for r in app.rows if r["company"] == "Figma")

            # Raw string values stay intact for callers/tests
            assert table.get_cell(stripe["dedup_key"], "fit") == "4.6"
            assert table.get_cell(figma["dedup_key"], "status") == "APPLIED"

            # High-tier Stripe cells get emerald; low-tier Figma cells get coral/emerald status
            assert table.cell_styles[(stripe["dedup_key"], "fit")].color.name == "#34d399"
            assert table.cell_styles[(stripe["dedup_key"], "score")].color.name == "#34d399"
            assert table.cell_styles[(stripe["dedup_key"], "match")].color.name == "#34d399"
            assert table.cell_styles[(figma["dedup_key"], "fit")].color.name == "#f87171"
            assert table.cell_styles[(figma["dedup_key"], "match")].color.name == "#f87171"
            assert table.cell_styles[(figma["dedup_key"], "status")].color.name == "#34d399"

    asyncio.run(drive())


def test_clickable_tab_bar_switches_tabs(db_path: Path, tmp_path: Path) -> None:
    """Clicking any rendered tab pill on TabBar row 0 activates that tab."""

    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test(size=(160, 40)) as pilot:
            tab_bar = app.query_one("#tabs", TabBar)
            applied_idx = TABS.index("APPLIED")
            lo, hi = tab_bar.tab_spans[applied_idx]
            click_x = tab_bar.styles.padding.left + (lo + hi) // 2

            await pilot.click(TabBar, offset=(click_x, 0))
            await pilot.pause()

            assert app.tab_idx == applied_idx
            assert [r["company"] for r in app.rows] == ["Figma"]

    asyncio.run(drive())


def test_clear_filters_and_empty_state(db_path: Path, tmp_path: Path) -> None:
    """Pressing C clears all active filters and restores rows from the actionable empty state."""

    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test(size=(160, 40)) as pilot:
            app.f_72h = True
            app.loc_query = "antarctica"
            app.search_query = "nonexistent"
            app._reload(0)
            await pilot.pause()

            assert app.rows == []
            detail_rendered = str(app.query_one("#detail").render())
            assert "No jobs match the current filters." in detail_rendered
            assert "clear all filters" in detail_rendered

            await pilot.press("C")
            await pilot.pause()

            assert app.f_72h is False
            assert app.loc_query is None
            assert app.search_query is None
            assert len(app.rows) == 1

    asyncio.run(drive())


def test_layout_cycle_and_help_modal(db_path: Path, tmp_path: Path) -> None:
    """Backslash cycles split/wide/table-only layouts, and F1 toggles HelpModal."""

    async def drive() -> None:
        app = _app(db_path, tmp_path)
        async with app.run_test(size=(160, 40)) as pilot:
            workspace = app.query_one("#workspace")
            assert not workspace.has_class("layout-wide")
            assert not workspace.has_class("layout-table")

            # 1. Split -> Wide JD
            await pilot.press("backslash")
            await pilot.pause()
            assert workspace.has_class("layout-wide")
            assert "Wide JD 42/58" in str(app.query_one("#score").render())

            # 2. Wide JD -> Table only
            await pilot.press("backslash")
            await pilot.pause()
            assert workspace.has_class("layout-table")
            assert not workspace.has_class("layout-wide")

            # 3. Table only -> Split
            await pilot.press("backslash")
            await pilot.pause()
            assert not workspace.has_class("layout-table")

            # 4. F1 opens HelpModal; Esc closes it
            await pilot.press("f1")
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, HelpModal)

    asyncio.run(drive())
