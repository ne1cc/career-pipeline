from __future__ import annotations

import pandas as pd
import pytest

from cockpit import db
from cockpit.normalizer import load_rules, score_job


@pytest.mark.parametrize(
    "title",
    [
        "Retail Sales Associate",
        "Stock Associate - Night Shift",
        "Café Server",
        "Cafe Team Member",
        "Field Service Engineer",
        "Claims Adjuster Trainee",
        "BCBA Behavior Analyst",
    ],
)
def test_retail_and_non_tech_keywords_penalized_below_20(title):
    rules = load_rules()
    scored = score_job(
        title,
        "Uses Python, SQL, and dashboards in Seattle, WA.",
        rules,
        location="Seattle, WA",
        is_remote=False,
    )
    assert scored.disqualified_reason == "title_excluded"
    assert scored.score < 20.0


def test_wa_location_filter_uses_word_boundary_and_excludes_dc(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    path = tmp_path / "funnel.duckdb"
    rows = [
        {"id": "1", "site": "linkedin", "title": "SWE", "company": "SeattleCo", "location": "Seattle, WA", "job_url": "https://e.com/1"},
        {"id": "2", "site": "linkedin", "title": "SWE", "company": "BellevueCo", "location": "Bellevue, Washington", "job_url": "https://e.com/2"},
        {"id": "3", "site": "linkedin", "title": "SWE", "company": "DCCo1", "location": "Washington, DC", "job_url": "https://e.com/3"},
        {"id": "4", "site": "linkedin", "title": "SWE", "company": "DCCo2", "location": "Washington D.C.", "job_url": "https://e.com/4"},
        {"id": "5", "site": "linkedin", "title": "SWE", "company": "KawarthaCo", "location": "Kawartha, ON", "job_url": "https://e.com/5"},
        {"id": "6", "site": "linkedin", "title": "SWE", "company": "NewarkCo", "location": "Newark, NJ", "job_url": "https://e.com/6"},
        {"id": "7", "site": "linkedin", "title": "SWE", "company": "WaterlooCo", "location": "Waterloo, ON", "job_url": "https://e.com/7"},
        {"id": "8", "site": "linkedin", "title": "SWE", "company": "WarsawCo", "location": "Warsaw, PL", "job_url": "https://e.com/8"},
    ]
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))
        matched = {r["company"] for r in db.fetch_jobs(con, location="WA")}
    assert matched == {"SeattleCo", "BellevueCo"}


def test_dedup_prefers_non_linkedin_ats_url_within_batch_and_on_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    path = tmp_path / "funnel.duckdb"
    batch1 = pd.DataFrame(
        [
            {
                "id": "li-1",
                "site": "linkedin",
                "title": "Software Engineer I",
                "company": "Amazon",
                "location": "Seattle, WA",
                "job_url": "https://www.linkedin.com/jobs/view/12345",
                "job_url_direct": None,
                "description": "Python and SQL.",
            },
            {
                "id": "az-1",
                "site": "ats",
                "title": "Software Engineer I",
                "company": "Amazon Inc.",
                "location": "Seattle, WA",
                "job_url": "https://amazon.jobs/en/jobs/999",
                "job_url_direct": None,
                "description": "Python.",
            },
            {
                "id": "li-2",
                "site": "linkedin",
                "title": "Data Engineer",
                "company": "Microsoft",
                "location": "Redmond, WA",
                "job_url": "https://www.linkedin.com/jobs/view/67890",
                "job_url_direct": None,
                "description": "SQL and Spark.",
            },
        ]
    )
    batch2 = pd.DataFrame(
        [
            {
                "id": "ms-1",
                "site": "ats",
                "title": "Data Engineer",
                "company": "Microsoft Corporation",
                "location": "Redmond, WA",
                "job_url": "https://careers.microsoft.com/us/en/job/555",
                "job_url_direct": None,
                "description": "SQL.",
            }
        ]
    )
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, batch1)
        jobs = {r["company_norm"]: r for r in db.fetch_jobs(con)}
        assert jobs["amazon"]["apply_url"] == "https://amazon.jobs/en/jobs/999"
        assert jobs["microsoft"]["apply_url"] == "https://www.linkedin.com/jobs/view/67890"

        # Later ingest with non-LinkedIn ATS URL upgrades the stored LinkedIn URL.
        db.upsert_jobspy_frame(con, batch2)
        jobs_after = {r["company_norm"]: r for r in db.fetch_jobs(con)}
        assert jobs_after["microsoft"]["apply_url"] == "https://careers.microsoft.com/us/en/job/555"
        assert jobs_after["microsoft"]["site"] == "ats"


def test_wa_filter_ignores_spelled_out_dc_and_postings_that_exclude_wa(tmp_path):
    locations = {
        "DCLong": "Costa Mesa, California; Washington, District of Columbia",
        "Excluded": "Stafford, Virginia. States excluded from this job ad: CA, VA, WA",
        "Both": "Washington, DC; Seattle, Washington",
    }
    path = tmp_path / "funnel.duckdb"
    rows = [
        {"id": c, "site": "ats", "title": "SWE", "company": c, "location": loc, "job_url": f"https://e.com/{c}"}
        for c, loc in locations.items()
    ]
    with db.session(path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))
        assert [r["company"] for r in db.fetch_jobs(con, location="wa")] == ["Both"]


def test_wa_city_is_shown_first_for_multi_city_postings():
    assert db.wa_first("San Francisco, CA | New York City, NY | Seattle, WA") == "Seattle, WA +2"
    assert db.wa_first("Washington, DC; Sunnyvale, CA; • Bellevue, WA") == "Bellevue, WA +2"
    assert db.wa_first("Seattle, WA") == "Seattle, WA"
    assert db.wa_first("Remote, US") == "Remote, US"
