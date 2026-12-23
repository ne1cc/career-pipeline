from __future__ import annotations

import httpx

from jobspy import search_jobs_sources as src


def test_parse_ashby_payload_skips_unlisted_and_maps_fields():
    payload = {
        "jobs": [
            {
                "id": "a1",
                "title": "Data Analyst",
                "location": "Seattle, WA",
                "secondaryLocations": [{"location": "Remote"}],
                "isListed": True,
                "isRemote": True,
                "publishedAt": "2026-12-20T10:00:00Z",
                "jobUrl": "https://jobs.ashbyhq.com/onebrief/a1",
                "applyUrl": "https://jobs.ashbyhq.com/onebrief/a1/application",
                "descriptionPlain": "SQL and Python analytics.",
            },
            {"id": "a2", "title": "Hidden Role", "isListed": False, "jobUrl": "https://jobs.ashbyhq.com/onebrief/a2"},
        ]
    }
    rows = src.parse_ashby_payload("onebrief", payload)
    assert len(rows) == 1
    assert rows[0]["site"] == "ashby"
    assert rows[0]["company"] == "onebrief"
    assert rows[0]["job_url_direct"] == "https://jobs.ashbyhq.com/onebrief/a1/application"
    assert rows[0]["is_remote"] is True


def test_parse_greenhouse_payload_strips_html_description():
    payload = {
        "jobs": [
            {
                "id": 123,
                "title": "Analytics Engineer",
                "location": {"name": "San Francisco, CA"},
                "updated_at": "2026-12-21T08:00:00-08:00",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/123",
                "content": "<p>Build <strong>dbt</strong> models.</p>",
            }
        ]
    }
    rows = src.parse_greenhouse_payload("acme", payload)
    assert len(rows) == 1
    assert rows[0]["site"] == "greenhouse"
    assert rows[0]["description"] == "Build dbt models."


def test_parse_lever_payload_converts_epoch_ms():
    payload = [
        {
            "id": "lev-1",
            "text": "Data Engineer",
            "categories": {"location": "Remote, US"},
            "workplaceType": "remote",
            "createdAt": 1797753600000,
            "hostedUrl": "https://jobs.lever.co/acme/lev-1",
            "applyUrl": "https://jobs.lever.co/acme/lev-1/apply",
            "descriptionPlain": "Python pipelines",
        }
    ]
    rows = src.parse_lever_payload("acme", payload)
    assert len(rows) == 1
    assert rows[0]["date_posted"] == "2026-12-20"
    assert rows[0]["is_remote"] is True


def test_parse_smartrecruiters_payload_builds_direct_url():
    payload = {
        "content": [
            {
                "id": "sr-99",
                "name": "Data Analyst",
                "company": {"name": "JobsForHumanity"},
                "releasedDate": "2026-12-19T12:00:00Z",
                "location": {"city": "Seattle", "region": "WA", "country": "us", "remote": True},
            }
        ]
    }
    rows = src.parse_smartrecruiters_payload("JobsForHumanity", payload)
    assert len(rows) == 1
    assert rows[0]["job_url_direct"] == "https://jobs.smartrecruiters.com/JobsForHumanity/sr-99"
    assert rows[0]["is_remote"] is True


def test_deduplicate_jobs_prefers_direct_ats_url_and_drops_pk_dupes():
    board_rec = {
        "_source_name": "analyticsengineeringjobs",
        "_source_job_id": "1",
        "site": "analyticsengineeringjobs",
        "company": "Onebrief Inc.",
        "title": "Data Analyst",
        "job_url": "https://analyticsengineeringjobs.com/jobs/onebrief/data-analyst/",
        "job_url_direct": "https://analyticsengineeringjobs.com/jobs/onebrief/data-analyst/",
        "description": "Short blurb",
    }
    ats_rec = {
        "_source_name": "ashby",
        "_source_job_id": "a1",
        "site": "ashby",
        "company": "Onebrief",
        "title": "Data Analyst",
        "job_url": "https://jobs.ashbyhq.com/onebrief/a1",
        "job_url_direct": "https://jobs.ashbyhq.com/onebrief/a1/application",
        "description": "Full JD",
    }
    exact_dup = dict(ats_rec)
    out = src.deduplicate_jobs([board_rec, ats_rec, exact_dup])
    assert len(out) == 1
    assert out[0]["site"] == "ashby"
    assert out[0]["job_url_direct"] == "https://jobs.ashbyhq.com/onebrief/a1/application"


def test_board_parsers_extract_expected_fields():
    ld_list = """
    <script type="application/ld+json">
    {"@type":"ItemList","itemListElement":[{"url":"/jobs/acme/ae"}]}
    </script>
    """
    assert src.parse_itemlist_urls(ld_list, "https://analyticsengineeringjobs.com/") == [
        "https://analyticsengineeringjobs.com/jobs/acme/ae"
    ]

    ld_detail = """
    <script type="application/ld+json">
    {"@type":"JobPosting","title":"Analytics Engineer","datePosted":"2026-12-20",
     "hiringOrganization":{"name":"Acme"},"description":"<p>dbt + SQL</p>",
     "jobLocation":{"address":{"addressLocality":"Seattle","addressRegion":"WA","addressCountry":"US"}},
     "url":"https://analyticsengineeringjobs.com/jobs/acme/ae"}
    </script>
    """
    rec = src.parse_jobposting_ld("analyticsengineeringjobs", ld_detail, "https://analyticsengineeringjobs.com/jobs/acme/ae")
    assert rec is not None
    assert rec["company"] == "Acme"
    assert rec["location"] == "Seattle, WA, US"
    assert rec["description"] == "dbt + SQL"

    ts_html = """
    <div class="col-8">
      <a href="https://opal.dev"><h7>Opal</h7></a>
      <a href="https://jobs.ashbyhq.com/Opal/123"><h5 id="job-title">Data Analyst</h5></a>
      <span>Remote</span>
    </div>
    """
    ts_rows = src.parse_topstartups_html(ts_html)
    assert len(ts_rows) == 1
    assert ts_rows[0]["company"] == "Opal"
    assert src.is_direct_ats_url(ts_rows[0]["job_url_direct"])

    dj_html = '<a href="/Sheer-Science/BI-Analyst-Job~863781">BI Analyst – Sheer Science</a>'
    dj_rows = src.parse_datajobs_html(dj_html)
    assert len(dj_rows) == 1
    assert dj_rows[0]["title"] == "BI Analyst"
    assert dj_rows[0]["company"] == "Sheer Science"


def test_polite_fetcher_respects_robots_disallow():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="<html>ok</html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fetcher = src.PoliteFetcher(client, min_delay=0.0)
        assert fetcher.get_html("https://example.com/private/jobs") is None
        assert fetcher.get_html("https://example.com/public") == "<html>ok</html>"


def test_collect_sources_handles_single_source_failure_gracefully():
    def handler(request: httpx.Request) -> httpx.Response:
        if "broken" in str(request.url):
            return httpx.Response(500, text="error")
        if "ashbyhq.com" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": "ok1",
                            "title": "Data Analyst",
                            "location": "Remote, US",
                            "isRemote": True,
                            "publishedAt": "2026-12-20T00:00:00Z",
                            "jobUrl": "https://jobs.ashbyhq.com/good/ok1",
                        }
                    ]
                },
            )
        return httpx.Response(404, text="not found")

    cfg = {"ats": {"ashby": ["broken", "good"]}, "boards": {}}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        jobs, failures = src.collect_sources(
            cfg,
            selected_sources=["ashby"],
            hours_old=720,
            min_delay=0.0,
            client=client,
        )
    assert failures == 0
    assert len(jobs) == 1
    assert jobs[0]["company"] == "good"
