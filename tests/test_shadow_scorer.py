from __future__ import annotations

import asyncio
import json
import random

import pandas as pd
from typer.testing import CliRunner

from cockpit import cli, db, scorer
from cockpit.tui import CockpitTable, JobCockpitApp


def test_section_splitter_defaults_to_required() -> None:
    req, pref = scorer.split_jd_sections("We need SQL, Python, and dbt experience.")
    assert "SQL" in req
    assert pref == ""


def test_section_splitter_separates_preferred_block() -> None:
    jd = (
        "Required Qualifications:\n"
        "- SQL and Python\n\n"
        "Preferred Qualifications:\n"
        "- Airflow and Docker\n"
    )
    req, pref = scorer.split_jd_sections(jd)
    assert "SQL and Python" in req
    assert "Airflow" not in req
    assert "Airflow and Docker" in pref


def test_word_boundary_prevents_false_positives() -> None:
    res = scorer.score_job_description(
        "Digital Marketing Coordinator",
        "Work on digital campaigns and NoSQL spreadsheets.",
    )
    assert res.matched_skills == []
    assert res.match_score == 0.0


def test_scoring_weights_and_seniority_penalty() -> None:
    # 2 required skills (sql, dbt) = 4.0 pts, 1 preferred-only (airflow) = 0.5 pts -> 4.5 / 16 * 100 = 28.125 -> 28.1
    jd = (
        "Requirements:\n"
        "Strong SQL and dbt skills.\n"
        "Nice to Have:\n"
        "Experience with Airflow.\n"
    )
    junior = scorer.score_job_description("Analytics Engineer", jd)
    assert junior.seniority_penalty == 0
    assert junior.matched_skills == ["sql", "dbt", "orchestration"]
    assert junior.match_score == 28.1

    # Same JD with Senior title -> -40 penalty, clamped at 0.0
    senior = scorer.score_job_description("Sr. Analytics Engineer", jd)
    assert senior.seniority_penalty == -40
    assert senior.match_score == 0.0

    # 8/8 required skills (100%) + 6 years YoE (-40) -> 60.0
    full_jd = (
        "6+ years of experience with SQL, Python, dbt, Kimball, Tableau, "
        "Snowflake, Dagster, and GitHub Actions."
    )
    yoe_gated = scorer.score_job_description("Data Engineer", full_jd)
    assert yoe_gated.seniority_penalty == -40
    assert len(yoe_gated.matched_skills) == 8
    assert yoe_gated.match_score == 60.0


def test_idempotent_migration_and_ingest_hook(tmp_path) -> None:
    db_path = tmp_path / "shadow.duckdb"
    # Connect twice to verify idempotency
    con = db.connect(db_path)
    con.close()
    with db.session(db_path) as con:
        cols = {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'jobs_master'"
            ).fetchall()
        }
        assert {"match_score", "matched_skills", "seniority_penalty", "ab_group", "ab_outcome"} <= cols

        df = pd.DataFrame(
            [
                {
                    "id": "j1",
                    "site": "linkedin",
                    "company": "Acme Data",
                    "title": "Analytics Engineer",
                    "location": "Seattle, WA",
                    "is_remote": False,
                    "job_url": "https://example.com/1",
                    "description": "SQL, Python, dbt, Snowflake, Looker.",
                    "date_posted": "2026-11-20",
                },
                {
                    "id": "j2",
                    "site": "indeed",
                    "company": "Beta Corp",
                    "title": "Staff Data Engineer",
                    "location": "Remote",
                    "is_remote": True,
                    "job_url": "https://example.com/2",
                    "description": "7+ years experience with Python and Airflow.",
                    "date_posted": "2026-11-20",
                },
            ]
        )
        stats = db.upsert_jobspy_frame(con, df)
        assert stats["inserted"] == 2

        rows = con.execute(
            "SELECT title, match_score, matched_skills, seniority_penalty, ab_group FROM jobs_master ORDER BY title"
        ).fetchall()
        assert len(rows) == 2
        ae_row, staff_row = rows[0], rows[1]
        assert ae_row[1] is not None and ae_row[1] > 0
        assert "sql" in json.loads(ae_row[2])
        assert ae_row[3] == 0
        assert ae_row[4] in ("control", "scored")
        assert staff_row[3] == -40

        # Preserves ab_group on rescore_shadow_all
        original_groups = {
            r[0]: r[1]
            for r in con.execute("SELECT dedup_key, ab_group FROM jobs_master").fetchall()
        }
        updated = db.rescore_shadow_all(con)
        assert updated == 2
        after_groups = {
            r[0]: r[1]
            for r in con.execute("SELECT dedup_key, ab_group FROM jobs_master").fetchall()
        }
        assert after_groups == original_groups


def test_dry_run_does_not_mutate_db(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "dryrun.duckdb"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    with db.session(db_path) as con:
        con.execute(
            "INSERT INTO jobs_master (dedup_key, company, company_norm, title, apply_url, description, priority_score, resume_archetype, resume_path) "
            "VALUES ('k1', 'Alpha', 'alpha', 'Analytics Engineer', 'https://a', 'SQL, dbt, Snowflake', 20.0, 'data_eng', 'r.pdf'), "
            "('k2', 'Beta', 'beta', 'Barista', 'https://b', 'Make coffee', 5.0, 'analytics_msba', 'r.pdf')"
        )

    runner = CliRunner(env={"COLUMNS": "140"})
    result = runner.invoke(cli.app, ["rescore", "--dry-run", "--limit", "10"])
    assert result.exit_code == 0
    assert "Analytics Engineer" in result.stdout
    assert "Barista" in result.stdout

    # Confirm DB was not modified
    with db.session(db_path) as con:
        scores = con.execute("SELECT match_score FROM jobs_master ORDER BY dedup_key").fetchall()
        assert scores == [(None,), (None,)]


def test_ab_group_split_balance() -> None:
    rng = random.Random(42)
    groups = [scorer.assign_ab_group(rng) for _ in range(200)]
    assert 70 <= groups.count("control") <= 130
    assert 70 <= groups.count("scored") <= 130


def test_tui_displays_shadow_score_without_filtering(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "tui_shadow.duckdb"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    with db.session(db_path) as con:
        df = pd.DataFrame(
            [
                {
                    "id": "t1",
                    "site": "linkedin",
                    "company": "ShadowCo",
                    "title": "Business Intelligence Engineer",
                    "location": "Seattle, WA",
                    "is_remote": False,
                    "job_url": "https://example.com/t1",
                    "description": "SQL, Tableau, Snowflake, dbt.",
                    "date_posted": "2026-11-20",
                }
            ]
        )
        db.upsert_jobspy_frame(con, df)

    async def _run() -> None:
        app = JobCockpitApp(db_path=db_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            table = app.query_one(CockpitTable)
            assert table.row_count == 1
            detail_text = str(app.query_one("#detail").render())
            assert "Match:" in detail_text
            assert "Matched Skills:" in detail_text

    asyncio.run(_run())


def test_ingest_inbox_excel_drop_folder(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "inbox.duckdb"
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(cli, "DEFAULT_INBOX_DIR", inbox_dir)

    # Create a real .xlsx file and a temp lock file (~$) that should be ignored
    xlsx_path = inbox_dir / "Job_Report_2026_11_27.xlsx"
    pd.DataFrame(
        [
            {
                "id": "x1",
                "site": "linkedin",
                "company": "InboxCo",
                "title": "Analytics Engineer",
                "location": "Seattle, WA",
                "is_remote": False,
                "job_url": "https://example.com/inbox1",
                "description": "SQL, dbt, Snowflake.",
                "date_posted": "2026-11-27",
            }
        ]
    ).to_excel(xlsx_path, index=False, sheet_name="Action Items")
    (inbox_dir / "~$Job_Report_2026_11_27.xlsx").write_text("lock")

    runner = CliRunner()
    result = runner.invoke(cli.app, ["ingest", "--inbox"])
    assert result.exit_code == 0, result.stdout

    with db.session(db_path) as con:
        row = con.execute(
            "SELECT company, title, match_score FROM jobs_master WHERE company = 'InboxCo'"
        ).fetchone()
        assert row is not None
        assert row[1] == "Analytics Engineer"
        assert row[2] is not None and row[2] > 0


def test_open_cmd_prints_and_opens_inbox(tmp_path, monkeypatch) -> None:
    inbox_dir = tmp_path / "inbox"
    monkeypatch.setattr(cli, "DEFAULT_INBOX_DIR", inbox_dir)
    opened: list[str] = []
    monkeypatch.setattr(cli.macos, "open_file", lambda p: opened.append(str(p)))

    runner = CliRunner()
    res_path = runner.invoke(cli.app, ["open", "--path"])
    assert res_path.exit_code == 0
    assert str(inbox_dir) in res_path.stdout
    assert opened == []

    res_open = runner.invoke(cli.app, ["open"])
    assert res_open.exit_code == 0
    assert opened == [str(inbox_dir)]


def test_macos_open_url_uses_xdg_open_on_linux(monkeypatch) -> None:
    import subprocess
    from cockpit import macos

    calls: list[list[str]] = []

    def fail_open(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(macos.subprocess, "run", fail_open)
    monkeypatch.setattr(
        macos.subprocess,
        "Popen",
        lambda cmd, **kw: calls.append(list(cmd)),
    )
    macos.open_url("https://example.com/job", background=True)
    macos.open_file("/tmp/example")
    assert calls == [["xdg-open", "https://example.com/job"], ["xdg-open", "/tmp/example"]]
