from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from cockpit import db, exporters
from cockpit.tui import JobCockpitApp, NoteModal


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    path = tmp_path / "funnel.duckdb"
    rows = [
        {
            "id": "1",
            "site": "linkedin",
            "title": "Software Engineer I",
            "company": "SeattleCo",
            "location": "Seattle, WA",
            "job_url": "https://example.com/seattleco",
            "job_url_direct": None,
            "description": "Python and SQL.",
            "date_posted": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        },
        {
            "id": "2",
            "site": "indeed",
            "title": "Data Engineer",
            "company": "AustinCo",
            "location": "Austin, TX",
            "job_url": "https://example.com/austinco",
            "job_url_direct": None,
            "description": "DuckDB and Spark.",
            "date_posted": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        },
        {
            "id": "3",
            "site": "linkedin",
            "title": "Backend Engineer",
            "company": "OldBellevueCo",
            "location": "Bellevue, WA",
            "job_url": "https://example.com/oldbellevue",
            "job_url_direct": None,
            "description": "Go and Kubernetes.",
            "date_posted": "2020-01-01",
        },
    ]
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))
        # Make OldBellevueCo older than 72 hours so `t` filters it out.
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        con.execute("UPDATE jobs_master SET discovered_at = ? WHERE company = 'OldBellevueCo'", [old_ts])
    return path


def test_export_jobs_xlsx_writes_styled_workbook(tmp_path):
    rows = [
        {
            "priority_score": 42.0,
            "fit_score": 4.5,
            "match_score": 88.0,
            "company": "Stripe",
            "title": "Software Engineer",
            "location": "Seattle, WA",
            "is_remote": False,
            "site": "linkedin",
            "date_posted": "2026-12-08",
            "status": "QUEUED",
            "is_saved": True,
            "resume_archetype": "swe_backend",
            "apply_url": "https://stripe.com/jobs/1",
            "notes": "Referral pending",
        }
    ]
    out = exporters.export_jobs_xlsx(rows, tmp_path / "out_no_ext")
    assert out.suffix == ".xlsx"
    assert out.exists()

    wb = openpyxl.load_workbook(out)
    assert "Filtered Jobs" in wb.sheetnames
    ws = wb["Filtered Jobs"]
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref == "A1:N2"
    headers = [ws.cell(1, c).value for c in range(1, 15)]
    assert headers[:5] == ["Score", "Fit", "Match", "Company", "Title"]
    assert ws.cell(2, 4).value == "Stripe"
    assert ws.cell(2, 10).value == "NEW"
    link_cell = ws.cell(2, 13)
    assert link_cell.value == "Apply →"
    assert link_cell.hyperlink is not None
    assert link_cell.hyperlink.target == "https://stripe.com/jobs/1"


def test_tui_72h_and_location_filter_exports_filtered_xlsx(db_path, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / "Downloads").mkdir(parents=True, exist_ok=True)
    calls: list[tuple[str, str]] = []

    def fake_generate(system_prompt: str, user_content: str) -> str:
        calls.append((system_prompt, user_content))
        return "# Strategy Report\n\nApply to SeattleCo first."

    async def drive() -> None:
        app = JobCockpitApp(db_path, export_dir=tmp_path / "dossiers", generate=fake_generate)
        async with app.run_test() as pilot:
            # 1. Press `t` to filter by last 72 hours, then `/` + `WA` for Washington roles.
            await pilot.press("t")
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            assert isinstance(app.screen, NoteModal)
            app.screen.query_one("#note").value = "WA"
            await pilot.press("enter")
            await pilot.pause()
            assert [r["company"] for r in app.rows] == ["SeattleCo"]

            # 2. Press `W` to export the filtered list to .xlsx and trigger the strategy report.
            await pilot.press("W")
            await pilot.pause()
            assert isinstance(app.screen, NoteModal)
            default_val = app.screen.query_one("#note").value
            assert "72h" in default_val and "wa" in default_val.lower() and default_val.endswith(".xlsx")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            exported = Path(default_val)
            assert exported.exists()
            wb = openpyxl.load_workbook(exported)
            ws = wb["Filtered Jobs"]
            assert ws.max_row == 2  # header + 1 filtered row
            assert ws.cell(2, 4).value == "SeattleCo"
            assert ws.cell(2, 6).value == "Seattle, WA"

            report = exported.with_name(f"{exported.stem}_strategy.md")
            assert report.exists()
            assert "Apply to SeattleCo first." in report.read_text(encoding="utf-8")
            assert len(calls) == 1
            assert "SeattleCo" in calls[0][1]
            assert "https://example.com/seattleco" in calls[0][1]

    asyncio.run(drive())


def test_generate_export_strategy_report_includes_profile_and_links(tmp_path):
    rows = [
        {
            "priority_score": 27.0,
            "fit_score": None,
            "match_score": 50.0,
            "company": "Amazon",
            "title": "Data Engineer I | Security",
            "location": "Seattle, WA",
            "is_remote": False,
            "site": "linkedin",
            "date_posted": "2026-12-14",
            "status": "QUEUED",
            "is_saved": False,
            "resume_archetype": "data_eng",
            "apply_url": "https://amazon.jobs/en/jobs/123",
            "notes": "",
        }
    ]
    xlsx = exporters.export_jobs_xlsx(rows, tmp_path / "wa_export.xlsx")
    co_root = tmp_path / "career_ops"
    (co_root / "modes").mkdir(parents=True)
    (co_root / "cv.md").write_text("MSBA candidate with Nandi Security experience", encoding="utf-8")
    (co_root / "modes" / "_profile.md").write_text("Target: 2027 SWE/Data/Security", encoding="utf-8")

    captured: dict[str, str] = {}

    def fake_gen(sys_prompt: str, user_content: str) -> str:
        captured["sys"] = sys_prompt
        captured["user"] = user_content
        return "# Export Strategy\n\n- Tier 1: Amazon"

    report = exporters.generate_export_strategy_report(xlsx, fake_gen, career_ops_root=co_root)
    assert report == tmp_path / "wa_export_strategy.md"
    assert report.read_text(encoding="utf-8").strip() == "# Export Strategy\n\n- Tier 1: Amazon"
    assert "MSBA candidate" in captured["user"]
    assert "Target: 2027 SWE/Data/Security" in captured["user"]
    assert "Data Engineer I \\| Security" in captured["user"]
    assert "https://amazon.jobs/en/jobs/123" in captured["user"]


def test_tui_export_empty_view_does_not_open_modal(db_path, tmp_path):
    async def drive() -> None:
        app = JobCockpitApp(db_path, export_dir=tmp_path / "dossiers")
        async with app.run_test() as pilot:
            await pilot.press("slash")
            await pilot.pause()
            app.screen.query_one("#note").value = "NOWHERE_XYZ"
            await pilot.press("enter")
            await pilot.pause()
            assert app.rows == []

            await pilot.press("W")
            await pilot.pause()
            assert not isinstance(app.screen, NoteModal)

    asyncio.run(drive())
