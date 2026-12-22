from __future__ import annotations

import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from zoneinfo import ZoneInfo

import duckdb

from cockpit.models import FunnelState
from cockpit.normalizer import REPO_ROOT, load_rules, normalize_row
from cockpit.scorer import assign_ab_group, score_job_description

if TYPE_CHECKING:
    import pandas as pd
    import polars as pl

def resolve_db_path(given: Path | str | None = None) -> Path:
    """Resolve the canonical DuckDB database path.

    Order of precedence:
    1. Explicit argument `given`
    2. COCKPIT_DB_PATH or JOBSPY_DB_PATH environment variable
    3. If running inside a git worktree, the shared main repository's data/job_funnel.duckdb
    4. REPO_ROOT / "data" / "job_funnel.duckdb"
    """
    if given:
        return Path(given).expanduser().resolve()
    env = os.environ.get("COCKPIT_DB_PATH") or os.environ.get("JOBSPY_DB_PATH")
    if env:
        return Path(env).expanduser().resolve()

    git_file = REPO_ROOT / ".git"
    if git_file.is_file():
        try:
            content = git_file.read_text("utf-8").strip()
            if content.startswith("gitdir:"):
                gitdir_raw = content.split("gitdir:", 1)[1].strip()
                gitdir_path = Path(gitdir_raw)
                if not gitdir_path.is_absolute():
                    gitdir_path = (REPO_ROOT / gitdir_path).resolve()
                if "worktrees" in gitdir_path.parts:
                    wt_idx = gitdir_path.parts.index("worktrees")
                    common_git = Path(*gitdir_path.parts[:wt_idx])
                    main_repo = common_git.parent
                    main_db = main_repo / "data" / "job_funnel.duckdb"
                    if main_db.exists() or not (REPO_ROOT / "data" / "job_funnel.duckdb").exists():
                        return main_db.resolve()
        except OSError:
            pass

    return (REPO_ROOT / "data" / "job_funnel.duckdb").resolve()


DB_PATH = resolve_db_path()
TMUX_CACHE = Path(tempfile.gettempdir() if os.name == "nt" else "/tmp") / "jobcockpit_tmux.cache"
DAILY_GOAL = 15
PACIFIC = ZoneInfo("America/Los_Angeles")
# Every state that means the employer responded favourably, in pipeline order.
POSITIVE = (
    FunnelState.OA_RECEIVED.value,
    FunnelState.PHONE_SCREEN.value,
    FunnelState.TECH_ROUND.value,
    FunnelState.FINAL_ROUND.value,
    FunnelState.OFFER.value,
)
# (dedup_key, s): every status a job has held. A move that was undone straight away does not count.
# A job counts as opened once the cockpit has logged an open of its application page (`record_open`).
_OPENED_SQL = "SELECT dedup_key FROM state_transitions WHERE triggered_by = 'tui-open'"

_REACHED_SQL = """
    SELECT dedup_key, to_status AS s FROM (
        SELECT dedup_key, to_status, triggered_by,
               lead(triggered_by) OVER (PARTITION BY dedup_key ORDER BY transitioned_at, transition_id) AS nxt
        FROM state_transitions WHERE triggered_by <> 'tui-open')
    WHERE triggered_by <> 'undo' AND nxt IS DISTINCT FROM 'undo'
    UNION SELECT dedup_key, status FROM jobs_master
"""

SCHEMA = """
CREATE SEQUENCE IF NOT EXISTS transition_seq;
CREATE TABLE IF NOT EXISTS jobs_master (
    dedup_key VARCHAR PRIMARY KEY,
    jobspy_id VARCHAR,
    site VARCHAR,
    company VARCHAR NOT NULL,
    company_norm VARCHAR NOT NULL,
    title VARCHAR NOT NULL,
    location VARCHAR,
    is_remote BOOLEAN DEFAULT FALSE,
    apply_url VARCHAR NOT NULL,
    description VARCHAR,
    date_posted VARCHAR,
    discovered_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    priority_score DOUBLE NOT NULL,
    resume_archetype VARCHAR NOT NULL,
    resume_path VARCHAR NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'QUEUED',
    applied_at TIMESTAMPTZ,
    last_updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    notes VARCHAR,
    is_internship BOOLEAN DEFAULT FALSE,
    mentions_2027 BOOLEAN DEFAULT FALSE,
    wrong_season BOOLEAN DEFAULT FALSE,
    needs_return_to_school BOOLEAN DEFAULT FALSE,
    undergrad_only BOOLEAN DEFAULT FALSE,
    is_open BOOLEAN,
    last_verified_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS job_segments (
    dedup_key VARCHAR NOT NULL,
    segment VARCHAR NOT NULL,
    PRIMARY KEY (dedup_key, segment)
);
CREATE TABLE IF NOT EXISTS state_transitions (
    transition_id INTEGER PRIMARY KEY DEFAULT nextval('transition_seq'),
    dedup_key VARCHAR NOT NULL,
    from_status VARCHAR,
    to_status VARCHAR NOT NULL,
    triggered_by VARCHAR NOT NULL,
    notes VARCHAR,
    transitioned_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS is_remote BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS is_saved BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS saved_at TIMESTAMPTZ;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS fit_score DOUBLE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS intel_status VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS intel_path VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS intel_error VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS intel_hash VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS intel_updated_at TIMESTAMPTZ;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS folder_path VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS fit_category VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS tailored_resume_path VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS cover_letter_path VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS is_internship BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS mentions_2027 BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS wrong_season BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS needs_return_to_school BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS undergrad_only BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS is_open BOOLEAN;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS last_verified_at TIMESTAMPTZ;
-- VIEWED was briefly a status; an open is now only a logged event, so those jobs go back to the queue.
UPDATE jobs_master SET status = 'QUEUED' WHERE status = 'VIEWED';
CREATE TABLE IF NOT EXISTS ingest_manifest (
    file_path VARCHAR PRIMARY KEY,
    date_str VARCHAR NOT NULL,
    file_size BIGINT,
    mtime_epoch DOUBLE,
    row_count INTEGER,
    ingested_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS dismissed BOOLEAN DEFAULT FALSE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS match_score DOUBLE;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS matched_skills VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS seniority_penalty INTEGER DEFAULT 0;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS ab_group VARCHAR;
ALTER TABLE jobs_master ADD COLUMN IF NOT EXISTS ab_outcome VARCHAR;
"""

_INSERT_COLS = (
    "dedup_key, jobspy_id, site, company, company_norm, title, location, is_remote, apply_url, "
    "description, date_posted, priority_score, resume_archetype, resume_path, "
    "is_internship, mentions_2027, wrong_season, needs_return_to_school, undergrad_only, "
    "match_score, matched_skills, seniority_penalty, ab_group"
)
# TIMESTAMPTZ values come back as text so the driver never needs pytz.
_TS_COLS = ("discovered_at", "applied_at", "last_updated_at", "saved_at", "intel_updated_at", "last_verified_at")
_TS_AS_TEXT = f"* EXCLUDE ({', '.join(_TS_COLS)}), " + ", ".join(f"{c}::VARCHAR AS {c}" for c in _TS_COLS)
LOCK_RETRIES, LOCK_WAIT_S = 10, 0.2
# Tracks DB files whose SCHEMA DDL has already run in this process: resolved path -> (dev, ino, birthtime_ns).
_INITIALIZED_DBS: dict[Path, tuple[int, int, int]] = {}
# Expected `jobs_master` columns learned on first SCHEMA run so dropped/missing columns still trigger migration.
_EXPECTED_JOB_COLUMNS: frozenset[str] = frozenset()


def _db_file_identity(path: Path) -> tuple[int, int, int] | None:
    """Return a stable filesystem identity tuple for `path`, or None if the file does not exist yet."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, getattr(st, "st_birthtime_ns", 0))


def _jobs_master_columns(con: duckdb.DuckDBPyConnection) -> frozenset[str]:
    """Read `jobs_master` column names from DuckDB's in-memory catalog (read-only, no table scan)."""
    rows = con.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = 'jobs_master'").fetchall()
    return frozenset(r[0] for r in rows)


def reset_schema_cache() -> None:
    """Clear the per-process schema-initialization cache (useful for tests that recreate DB files)."""
    _INITIALIZED_DBS.clear()


def connect(path: Path | None = None, *, force_init: bool = False) -> duckdb.DuckDBPyConnection:
    """Open a DuckDB connection, retrying lock contention and running SCHEMA DDL only when needed.

    Contract:
    - Retries `duckdb.IOException` lock errors up to `LOCK_RETRIES` times (`LOCK_WAIT_S` between tries).
    - Skips `SCHEMA` when the DB file identity is cached and `jobs_master` still has all expected columns.
    - Runs `SCHEMA` on first open, `:memory:`, `force_init=True`, file replacement, or missing columns.

    Limits: Catalog check verifies `jobs_master` columns only; `force_init=True` forces full DDL.
    """
    global _EXPECTED_JOB_COLUMNS
    path = path or DB_PATH
    is_memory = str(path) == ":memory:"
    if not is_memory:
        path.parent.mkdir(parents=True, exist_ok=True)
    # 1. Open connection with bounded lock retries
    for attempt in range(LOCK_RETRIES + 1):
        try:
            con = duckdb.connect(str(path))
            break
        except duckdb.IOException as e:
            busy = any(s in str(e).lower() for s in ("lock", "used by another process"))
            if not busy or attempt == LOCK_RETRIES:
                raise
            time.sleep(LOCK_WAIT_S)
    # 2. Skip DDL/UPDATE migration when file identity matches and catalog still has every expected column
    if not is_memory and not force_init and _EXPECTED_JOB_COLUMNS:
        resolved = path.resolve()
        file_id = _db_file_identity(resolved)
        if file_id is not None and _INITIALIZED_DBS.get(resolved) == file_id:
            if _EXPECTED_JOB_COLUMNS.issubset(_jobs_master_columns(con)):
                return con
    # 3. Execute SCHEMA and record file identity + expected column set
    con.execute(SCHEMA)
    if not _EXPECTED_JOB_COLUMNS:
        _EXPECTED_JOB_COLUMNS = _jobs_master_columns(con)
    if not is_memory:
        resolved = path.resolve()
        new_id = _db_file_identity(resolved)
        if new_id is not None:
            _INITIALIZED_DBS[resolved] = new_id
    return con


@contextmanager
def session(path: Path | None = None) -> Iterator[duckdb.DuckDBPyConnection]:
    """Short-lived connection: open, use, close. Never hold one across an idle wait."""
    con = connect(path)
    try:
        yield con
    finally:
        con.close()


def min_score() -> float:
    return load_rules()["display"]["min_score"]


def scoreboard(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    midnight = datetime.now(PACIFIC).replace(hour=0, minute=0, second=0, microsecond=0)
    one = lambda sql, p=(): con.execute(sql, list(p)).fetchone()[0]  # noqa: E731
    return {
        "applied_today": one(
            "SELECT count(*) FROM jobs_master WHERE applied_at >= CAST(? AS TIMESTAMPTZ)", [midnight.isoformat()]
        ),
        "queued": one(
            "SELECT count(*) FROM jobs_master WHERE status = 'QUEUED' AND (is_open IS NULL OR is_open = TRUE) AND priority_score >= ?", [min_score()]
        ),
        "queued_72h": one(
            "SELECT count(*) FROM jobs_master WHERE status = 'QUEUED' AND (is_open IS NULL OR is_open = TRUE) AND priority_score >= ? "
            "AND (epoch(discovered_at) >= epoch(now()) - 72 * 3600 "
            "OR (date_posted IS NOT NULL AND try_cast(date_posted as DATE) >= CURRENT_DATE - INTERVAL 3 DAY))",
            [min_score()],
        ),
        "hold": one("SELECT count(*) FROM jobs_master WHERE status = 'REFERRAL_HOLD'"),
        "viewed": one(
            f"SELECT count(*) FROM jobs_master WHERE status = 'QUEUED' AND NOT COALESCE(is_saved, FALSE) "
            f"AND dedup_key IN ({_OPENED_SQL})"
        ),
        "saved": one("SELECT count(*) FROM jobs_master WHERE is_saved"),
        "positive": one(f"SELECT count(DISTINCT dedup_key) FROM ({_positive_keys_sql()})"),
        **dossier_counts(con),
    }


def dossier_counts(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Count saved jobs whose dossier is in flight, split by first-time vs re-run.

    Contract: returns dossiers_generating (running, never evaluated before), dossiers_regenerating
    (running, a real evaluation already exists) and dossiers_pending (waiting for the intel worker).
    Limits: "evaluated before" means fit_category holds a real category; it is only written by a
    successful evaluation (stubs carry 'pending') and survives Re-eval, which clears just fit_score.
    """
    generating, regenerating, pending = con.execute(
        """SELECT count(*) FILTER (WHERE intel_status = 'running' AND coalesce(fit_category, 'pending') = 'pending'),
                  count(*) FILTER (WHERE intel_status = 'running' AND coalesce(fit_category, 'pending') <> 'pending'),
                  count(*) FILTER (WHERE intel_status = 'pending')
           FROM jobs_master WHERE is_saved"""
    ).fetchone()
    return {"dossiers_generating": generating, "dossiers_regenerating": regenerating, "dossiers_pending": pending}


def fetch_dossier_runs(con: duckdb.DuckDBPyConnection, limit: int = 100) -> list[dict[str, Any]]:
    """Return saved jobs with an intel/dossier status, active runs first.

    Contract:
    - Includes saved jobs (`is_saved = TRUE`) whose `intel_status` is in
      `('running', 'pending', 'failed', 'done')`.
    - Orders by lifecycle priority (`running` -> `pending` -> `failed` -> `done`),
      then `intel_updated_at DESC NULLS LAST`, then `priority_score DESC`.
    - Returns plain dicts ready for display in `DossierRunsModal`.
    """
    rows = con.execute(
        """SELECT dedup_key, company, title, intel_status, fit_score, fit_category,
                  intel_path, intel_error, intel_updated_at
           FROM jobs_master
           WHERE is_saved = TRUE
             AND intel_status IN ('running', 'pending', 'failed', 'done')
           ORDER BY CASE intel_status
                        WHEN 'running' THEN 0
                        WHEN 'pending' THEN 1
                        WHEN 'failed' THEN 2
                        WHEN 'done' THEN 3
                        ELSE 4
                    END,
                    intel_updated_at DESC NULLS LAST,
                    priority_score DESC
           LIMIT ?""",
        [limit],
    ).fetchall()
    cols = (
        "dedup_key",
        "company",
        "title",
        "intel_status",
        "fit_score",
        "fit_category",
        "intel_path",
        "intel_error",
        "intel_updated_at",
    )
    return [dict(zip(cols, r)) for r in rows]


def tmux_line(board: dict[str, int]) -> str:
    """Format the compact tmux status-bar summary for queued jobs."""
    recent = f" (72h:{board.get('queued_72h', 0)})" if "queued_72h" in board else ""
    return f"New:{board['queued']}{recent}"


def write_tmux_cache(con: duckdb.DuckDBPyConnection) -> None:
    """Atomic replace so `cockpit tmux-status` never reads a half-written file."""
    tmp = TMUX_CACHE.with_name(TMUX_CACHE.name + f".{os.getpid()}.tmp")
    tmp.write_text(tmux_line(scoreboard(con)) + "\n")
    os.replace(tmp, TMUX_CACHE)


def upsert_jobspy_frame(
    con: duckdb.DuckDBPyConnection,
    df: pl.DataFrame | pd.DataFrame,
    rules: dict[str, Any] | None = None,
    progress_callback: Any = None,
) -> dict[str, int]:
    import polars as pl

    rules = rules or load_rules()
    if isinstance(df, pl.DataFrame):
        records = df.iter_rows(named=True)
        total = df.height
    else:
        records = df.to_dict(orient="records")
        total = len(df)

    rows, pairs = [], set()  # pairs: one job can sit in several scraper sheets
    for idx, r in enumerate(records):
        if progress_callback and idx % 250 == 0:
            progress_callback(idx, total)
        if (j := normalize_row(r, rules)) is None:
            continue
        row_dict = j.model_dump(mode="json")
        shadow = score_job_description(j.title, j.description)
        row_dict["match_score"] = shadow.match_score
        row_dict["matched_skills"] = shadow.matched_skills_json
        row_dict["seniority_penalty"] = shadow.seniority_penalty
        row_dict["ab_group"] = assign_ab_group()
        row_dict["_is_linkedin"] = "linkedin.com" in (j.apply_url or "").lower()
        rows.append(row_dict)
        if r.get("segment"):
            pairs.add((j.dedup_key, r["segment"]))
    if progress_callback:
        progress_callback(total, total)
    stats = {"seen": total, "invalid": total - len(rows), "inserted": 0, "duplicates": 0}
    if rows:
        # Best-scored copy wins when one batch holds the same job from several boards.
        # Explicit schema prevents polars from inferring pl.Null when the first 100+ rows have None.
        schema = {
            "dedup_key": pl.String,
            "jobspy_id": pl.String,
            "site": pl.String,
            "company": pl.String,
            "company_norm": pl.String,
            "title": pl.String,
            "location": pl.String,
            "is_remote": pl.Boolean,
            "apply_url": pl.String,
            "description": pl.String,
            "date_posted": pl.String,
            "priority_score": pl.Float64,
            "resume_archetype": pl.String,
            "resume_path": pl.String,
            "is_internship": pl.Boolean,
            "mentions_2027": pl.Boolean,
            "wrong_season": pl.Boolean,
            "needs_return_to_school": pl.Boolean,
            "undergrad_only": pl.Boolean,
            "match_score": pl.Float64,
            "matched_skills": pl.String,
            "seniority_penalty": pl.Int32,
            "ab_group": pl.String,
            "_is_linkedin": pl.Boolean,
        }
        batch = (
            pl.DataFrame(rows, schema=schema)
            # Prefer non-LinkedIn ATS URLs over LinkedIn redirect links, then highest score.
            .sort(["_is_linkedin", "priority_score"], descending=[False, True], maintain_order=True)
            .unique(subset="dedup_key", keep="first", maintain_order=True)
            .drop("_is_linkedin")
        )
        before = con.execute("SELECT count(*) FROM jobs_master").fetchall()[0][0]
        con.register("incoming", batch.to_arrow())
        try:
            con.execute(
                f"INSERT INTO jobs_master ({_INSERT_COLS}) SELECT {_INSERT_COLS} FROM incoming "
                "ON CONFLICT (dedup_key) DO UPDATE SET "
                "apply_url = CASE "
                "WHEN lower(jobs_master.apply_url) LIKE '%linkedin.com%' "
                "AND lower(EXCLUDED.apply_url) NOT LIKE '%linkedin.com%' "
                "THEN EXCLUDED.apply_url ELSE jobs_master.apply_url END, "
                "site = CASE "
                "WHEN lower(jobs_master.apply_url) LIKE '%linkedin.com%' "
                "AND lower(EXCLUDED.apply_url) NOT LIKE '%linkedin.com%' "
                "THEN COALESCE(EXCLUDED.site, jobs_master.site) ELSE jobs_master.site END, "
                "is_internship = COALESCE(jobs_master.is_internship, EXCLUDED.is_internship), "
                "mentions_2027 = COALESCE(jobs_master.mentions_2027, EXCLUDED.mentions_2027), "
                "wrong_season = COALESCE(jobs_master.wrong_season, EXCLUDED.wrong_season), "
                "needs_return_to_school = COALESCE(jobs_master.needs_return_to_school, EXCLUDED.needs_return_to_school), "
                "undergrad_only = COALESCE(jobs_master.undergrad_only, EXCLUDED.undergrad_only), "
                "match_score = COALESCE(jobs_master.match_score, EXCLUDED.match_score), "
                "matched_skills = COALESCE(jobs_master.matched_skills, EXCLUDED.matched_skills), "
                "seniority_penalty = COALESCE(jobs_master.seniority_penalty, EXCLUDED.seniority_penalty), "
                "ab_group = COALESCE(jobs_master.ab_group, EXCLUDED.ab_group)"
            )
        finally:
            con.unregister("incoming")
        stats["inserted"] = con.execute("SELECT count(*) FROM jobs_master").fetchall()[0][0] - before
        if pairs:
            con.register("seg_in", pl.DataFrame(sorted(pairs), schema=["dedup_key", "segment"], orient="row").to_arrow())
            try:
                con.execute("INSERT INTO job_segments SELECT dedup_key, segment FROM seg_in ON CONFLICT DO NOTHING")
            finally:
                con.unregister("seg_in")
        stats["duplicates"] = len(rows) - stats["inserted"]
    write_tmux_cache(con)
    return stats


def transition_job_state(
    con: duckdb.DuckDBPyConnection,
    dedup_key: str,
    new_status: FunnelState,
    triggered_by: str,
    notes: str | None = None,
) -> dict[str, Any]:
    con.begin()
    try:
        row = con.execute("SELECT status, applied_at, notes FROM jobs_master WHERE dedup_key = ?", [dedup_key]).fetchone()
        if row is None:
            raise KeyError(dedup_key)
        prev_snapshot = {"status": row[0], "applied_at": row[1], "notes": row[2]}
        con.execute(
            """UPDATE jobs_master SET status = ?, last_updated_at = CURRENT_TIMESTAMP,
                   applied_at = CASE WHEN ? = 'APPLIED' THEN CURRENT_TIMESTAMP ELSE applied_at END,
                   notes = COALESCE(CAST(? AS VARCHAR), notes)
               WHERE dedup_key = ?""",
            [new_status.value, new_status.value, notes, dedup_key],
        )
        con.execute(
            "INSERT INTO state_transitions (dedup_key, from_status, to_status, triggered_by, notes) "
            "VALUES (?, ?, ?, ?, ?)",
            [dedup_key, row[0], new_status.value, triggered_by, notes],
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    write_tmux_cache(con)
    return prev_snapshot


def record_open(con: duckdb.DuckDBPyConnection, dedup_key: str) -> None:
    """Log that the job's application page was opened, without changing the job.

    Contract: adds one `state_transitions` row with `triggered_by='tui-open'` and from = to = the
    current status. The job's status, saved flag and timestamps are untouched.
    Limits: every open is logged, so opening twice gives two rows; an unknown key raises KeyError.
    """
    row = con.execute("SELECT status FROM jobs_master WHERE dedup_key = ?", [dedup_key]).fetchone()
    if row is None:
        raise KeyError(dedup_key)
    con.execute(
        "INSERT INTO state_transitions (dedup_key, from_status, to_status, triggered_by) VALUES (?, ?, ?, 'tui-open')",
        [dedup_key, row[0], row[0]],
    )


def restore_job_state(
    con: duckdb.DuckDBPyConnection,
    dedup_key: str,
    snapshot: dict[str, Any],
) -> None:
    """Restores a previous status, applied_at, and notes (used by undo), recording an audit row."""
    con.begin()
    try:
        row = con.execute("SELECT status FROM jobs_master WHERE dedup_key = ?", [dedup_key]).fetchone()
        if row is None:
            raise KeyError(dedup_key)
        current_status = row[0]
        con.execute(
            """UPDATE jobs_master SET status = ?, last_updated_at = CURRENT_TIMESTAMP,
                   applied_at = ?, notes = ?
               WHERE dedup_key = ?""",
            [snapshot["status"], snapshot.get("applied_at"), snapshot.get("notes"), dedup_key],
        )
        con.execute(
            "INSERT INTO state_transitions (dedup_key, from_status, to_status, triggered_by, notes) "
            "VALUES (?, ?, ?, 'undo', ?)",
            [dedup_key, current_status, snapshot["status"], snapshot.get("notes")],
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    write_tmux_cache(con)


def toggle_saved(
    con: duckdb.DuckDBPyConnection,
    dedup_key: str,
    intel_path: str | None = None,
    folder_path: str | None = None,
) -> bool:
    """Toggle is_saved. When true, sets saved_at and marks intel_status='pending' if not already done."""
    con.begin()
    try:
        row = con.execute("SELECT is_saved, intel_status FROM jobs_master WHERE dedup_key = ?", [dedup_key]).fetchone()
        if row is None:
            raise KeyError(dedup_key)
        now_saved = not bool(row[0])
        intel_status = row[1]
        if now_saved:
            new_intel = "pending" if intel_status != "done" else "done"
            con.execute(
                """UPDATE jobs_master SET is_saved = TRUE, saved_at = CURRENT_TIMESTAMP,
                       last_updated_at = CURRENT_TIMESTAMP, intel_status = ?,
                       intel_path = COALESCE(?, intel_path),
                       folder_path = COALESCE(?, folder_path)
                   WHERE dedup_key = ?""",
                [new_intel, intel_path, folder_path, dedup_key],
            )
        else:
            con.execute(
                """UPDATE jobs_master SET is_saved = FALSE, last_updated_at = CURRENT_TIMESTAMP
                   WHERE dedup_key = ?""",
                [dedup_key],
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
    write_tmux_cache(con)
    return now_saved


def queue_intel(con: duckdb.DuckDBPyConnection, dedup_key: str) -> str:
    """Make sure a dossier is on its way for this job; returns its resulting intel_status.

    Contract: stars the job (the dossier worker only claims saved jobs), then leaves 'done',
    'pending' and 'running' alone and moves anything else (never run, 'failed') to 'pending'.
    Unlike `toggle_saved`, calling it twice changes nothing the second time.
    """
    con.begin()
    try:
        row = con.execute("SELECT is_saved, intel_status FROM jobs_master WHERE dedup_key = ?", [dedup_key]).fetchone()
        if row is None:
            raise KeyError(dedup_key)
        status = row[1] if row[1] in ("done", "pending", "running") else "pending"
        con.execute(
            """UPDATE jobs_master SET is_saved = TRUE,
                   saved_at = CASE WHEN is_saved THEN saved_at ELSE CURRENT_TIMESTAMP END,
                   intel_status = ?, intel_error = CASE WHEN ? = 'pending' THEN NULL ELSE intel_error END,
                   last_updated_at = CURRENT_TIMESTAMP
               WHERE dedup_key = ?""",
            [status, status, dedup_key],
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    write_tmux_cache(con)
    return status


def get_job(con: duckdb.DuckDBPyConnection, dedup_key: str) -> dict[str, Any] | None:
    """One jobs_master row as a dict (timestamps as text, like `claim_intel`), or None."""
    cur = con.execute(f"SELECT {_TS_AS_TEXT} FROM jobs_master WHERE dedup_key = ?", [dedup_key])
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row)) if row else None


def set_dismissed(con: duckdb.DuckDBPyConnection, dedup_keys: list[str], dismissed: bool) -> None:
    """Flags jobs as not worth exploring; status is untouched so funnel counts and undo are unaffected."""
    if not dedup_keys:
        return
    marks = ", ".join("?" for _ in dedup_keys)
    con.execute(f"UPDATE jobs_master SET dismissed = ? WHERE dedup_key IN ({marks})", [dismissed, *dedup_keys])


def set_job_note(con: duckdb.DuckDBPyConnection, dedup_key: str, note: str | None) -> None:
    con.execute(
        "UPDATE jobs_master SET notes = ?, last_updated_at = CURRENT_TIMESTAMP WHERE dedup_key = ?",
        [note, dedup_key],
    )


def set_description(con: duckdb.DuckDBPyConnection, dedup_key: str, description: str) -> None:
    """Store a backfilled job description (fetched from the posting URL) for one job."""
    con.execute(
        "UPDATE jobs_master SET description = ?, last_updated_at = CURRENT_TIMESTAMP WHERE dedup_key = ?",
        [description, dedup_key],
    )


def claim_intel(con: duckdb.DuckDBPyConnection, limit: int = 2) -> list[dict[str, Any]]:
    """Atomically claim pending jobs for intel processing, marking them running."""
    con.begin()
    try:
        keys = [
            r[0]
            for r in con.execute(
                """SELECT dedup_key FROM jobs_master
                   WHERE is_saved = TRUE AND intel_status = 'pending'
                   ORDER BY priority_score DESC
                   LIMIT ?""",
                [limit],
            ).fetchall()
        ]
        if not keys:
            con.commit()
            return []
        con.execute(
            f"""UPDATE jobs_master SET intel_status = 'running', intel_updated_at = CURRENT_TIMESTAMP
                WHERE dedup_key IN ({', '.join('?' for _ in keys)})""",
            keys,
        )
        cur = con.execute(
            f"SELECT {_TS_AS_TEXT} FROM jobs_master WHERE dedup_key IN ({', '.join('?' for _ in keys)})",
            keys,
        )
        cols = [d[0] for d in cur.description]
        jobs = [dict(zip(cols, r)) for r in cur.fetchall()]
        con.commit()
        return jobs
    except Exception:
        con.rollback()
        raise


def finish_intel(
    con: duckdb.DuckDBPyConnection,
    dedup_key: str,
    status: str,
    fit_score: float | None = None,
    path: str | None = None,
    error: str | None = None,
    intel_hash: str | None = None,
    folder_path: str | None = None,
    fit_category: str | None = None,
    tailored_resume_path: str | None = None,
    cover_letter_path: str | None = None,
) -> None:
    con.execute(
        """UPDATE jobs_master SET
               intel_status = ?,
               fit_score = ?,
               intel_path = ?,
               intel_error = ?,
               intel_hash = ?,
               folder_path = COALESCE(?, folder_path),
               fit_category = COALESCE(?, fit_category),
               tailored_resume_path = COALESCE(?, tailored_resume_path),
               cover_letter_path = COALESCE(?, cover_letter_path),
               intel_updated_at = CURRENT_TIMESTAMP
           WHERE dedup_key = ?""",
        [
            status,
            fit_score,
            path,
            error,
            intel_hash,
            folder_path,
            fit_category,
            tailored_resume_path,
            cover_letter_path,
            dedup_key,
        ],
    )


def requeue_stale_intel(con: duckdb.DuckDBPyConnection, minutes: int = 15) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    rows = con.execute(
        """SELECT dedup_key FROM jobs_master
           WHERE intel_status = 'running' AND intel_updated_at < CAST(? AS TIMESTAMPTZ)""",
        [cutoff],
    ).fetchall()
    if rows:
        keys = [r[0] for r in rows]
        con.execute(
            f"UPDATE jobs_master SET intel_status = 'pending' WHERE dedup_key IN ({', '.join('?' for _ in keys)})",
            keys,
        )
    return len(rows)


def expire_stale_referral_holds(con: duckdb.DuckDBPyConnection, hours: int = 24) -> int:
    """Move holds older than `hours` to REFERRAL_STALE so they surface before the ATS queue closes."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    keys = [
        r[0]
        for r in con.execute(
            "SELECT dedup_key FROM jobs_master WHERE status = 'REFERRAL_HOLD' "
            "AND last_updated_at < CAST(? AS TIMESTAMPTZ)",
            [cutoff],
        ).fetchall()
    ]
    for key in keys:
        transition_job_state(con, key, FunnelState.REFERRAL_STALE, "system", f"hold older than {hours}h")
    return len(keys)


def set_resume_archetype(con: duckdb.DuckDBPyConnection, dedup_key: str, archetype: str, resume_path: str) -> None:
    con.execute(
        "UPDATE jobs_master SET resume_archetype = ?, resume_path = ?, last_updated_at = CURRENT_TIMESTAMP "
        "WHERE dedup_key = ?",
        [archetype, resume_path, dedup_key],
    )


# Washington state: the DC spellings are removed before looking for "WA" / "Washington".
_DC = r"\bwashington,?\s*(d\.?c\b\.?|district of columbia)"
_WA = r"\b(wa|washington)\b"


def wa_first(location: str) -> str:
    """Lead a multi-city location with its Washington-state entry, so the WA filter's match is visible."""
    parts = [p.strip(" \t•") for p in re.split(r"[;|]", location) if p.strip(" \t•")]
    for part in parts:
        if re.search(_WA, re.sub(_DC, "", part, flags=re.I), re.I):
            return part if len(parts) == 1 else f"{part} +{len(parts) - 1}"
    return location


_INTERN_SQL = "is_internship = TRUE AND (is_open IS NULL OR is_open = TRUE) AND (undergrad_only IS NULL OR undergrad_only = FALSE)"
_NEW_GRAD_SQL = (
    "NOT is_internship AND (is_open IS NULL OR is_open = TRUE) "
    "AND (site = 'simplify_campus' OR regexp_matches(lower(title), '(new grad|early career|university grad|campus|junior|associate|rotational|entry[- ]level|trainee)'))"
)
# Tab names the cockpit shows; each is one exclusive stage of a job's life (see `_job_filter`).
TAB_STATUSES = ("NEW", "VIEWED", "SAVED", "HOLD", "APPLIED", "INTERVIEWS", "CLOSED", "DISMISSED")


def _job_filter(
    status: str | None = None,
    floor: float | None = None,
    segment: str | None = None,
    location: str | None = None,
    query: str | None = None,
    hours: int | None = None,
    jd_keywords: list[str] | str | None = None,
    date_filter: str | None = None,
    new_grad: bool = False,
    intern: bool = False,
) -> tuple[list[str], list[Any], str]:
    """Build the WHERE clauses, parameters and ORDER BY shared by `fetch_jobs` and `count_tabs`.

    Contract: `status` picks the stage (a tab name, a legacy view name or a raw status); every other
    argument only narrows it. `new_grad` / `intern` are filters that stack on any stage.
    """
    clauses, params = [], []
    order_by = "priority_score DESC, discovered_at"
    if status == "APPLIED":
        clauses.append("status = 'APPLIED'")
        order_by = "applied_at DESC NULLS LAST, last_updated_at DESC"
    elif status == "VIEWED":
        # Opened but not yet acted on: saving, applying or skipping takes a job out of this view.
        clauses.append(f"status = 'QUEUED' AND NOT COALESCE(is_saved, FALSE) AND dedup_key IN ({_OPENED_SQL})")
        order_by = "opened_at DESC"  # most recently opened first
    elif status == "INTERVIEWS":
        clauses.append(f"status IN ({', '.join(repr(s) for s in POSITIVE)})")
        order_by = "last_updated_at DESC"
    elif status == "SAVED":
        clauses.append("is_saved = TRUE")
        order_by = "fit_score DESC NULLS LAST, priority_score DESC, discovered_at"
    elif status == "DISMISSED":
        clauses.append("dismissed = TRUE")
        order_by = "priority_score DESC, discovered_at"
    elif status == "NEW":
        # Untouched: not yet opened, saved, applied or skipped. Opening a job moves it to VIEWED.
        clauses.append(
            f"status = 'QUEUED' AND (is_open IS NULL OR is_open = TRUE) AND NOT COALESCE(is_saved, FALSE) "
            f"AND dedup_key NOT IN ({_OPENED_SQL})"
        )
    elif status == "HOLD":
        clauses.append("status IN ('REFERRAL_HOLD', 'REFERRAL_STALE')")
    elif status == "CLOSED":
        clauses.append("status IN ('SKIPPED', 'REJECTED')")
        order_by = "last_updated_at DESC"
    elif status == "INTERN":
        clauses.append(_INTERN_SQL)
    elif status == "NEW_GRAD":
        clauses.append(f"status = 'QUEUED' AND {_NEW_GRAD_SQL}")
    elif status in ("72H", "QUEUED_72H"):
        clauses.append("status = 'QUEUED' AND (is_open IS NULL OR is_open = TRUE)")
        hours = hours or 72
    elif status == "QUEUED":
        clauses.append("status = 'QUEUED' AND (is_open IS NULL OR is_open = TRUE)")
    elif status:
        clauses.append("status = ?")
        params.append(status)
    if new_grad:
        clauses.append(f"({_NEW_GRAD_SQL})")
    if intern:
        clauses.append(f"({_INTERN_SQL})")
    if hours is not None:
        d = max(1, (hours + 23) // 24)
        clauses.append(
            "(epoch(discovered_at) >= epoch(now()) - ? * 3600 "
            "OR (date_posted IS NOT NULL AND try_cast(date_posted as DATE) >= CURRENT_DATE - (? * INTERVAL 1 DAY)))"
        )
        params.extend([hours, d])
    if floor is not None and status not in ("SAVED", "VIEWED"):
        clauses.append("(status <> 'QUEUED' OR is_saved OR priority_score >= ?)")
        params.append(floor)
    if segment and status != "SAVED":
        clauses.append("dedup_key IN (SELECT dedup_key FROM job_segments WHERE segment = ?)")
        params.append(segment)
    if location and status != "SAVED":
        loc_q = location.strip().lower()
        if loc_q == "wa":
            # Any listed city may match; a posting that lists excluded states does not offer WA.
            clauses.append(
                "(regexp_matches(regexp_replace(COALESCE(location, ''), ?, '', 'gi'), ?, 'i') "
                "AND NOT regexp_matches(COALESCE(location, ''), 'excluded', 'i'))"
            )
            params += [_DC, _WA]
        else:
            clauses.append("(lower(COALESCE(location, '')) LIKE ? OR (is_remote AND ? = 'remote'))")
            params += [f"%{loc_q}%", loc_q]
    if date_filter:
        norm_date = date_filter.strip().replace("-", "_").replace("/", "_")
        clauses.append(
            "(strftime(discovered_at, '%Y_%m_%d') LIKE ? OR strftime(discovered_at, '%m_%d') LIKE ? "
            "OR strftime(discovered_at, '%Y-%m-%d') LIKE ? OR strftime(discovered_at, '%m/%d') LIKE ?)"
        )
        params.extend([f"%{norm_date}%", f"%{norm_date}%", f"%{date_filter.strip()}%", f"%{date_filter.strip()}%"])
    if query:
        # If query contains commas, split into multiple required keyword terms
        subterms = [t.strip() for t in query.split(",") if t.strip()]
        if len(subterms) > 1:
            for term in subterms:
                term_q = f"%{term.lower()}%"
                clauses.append("(lower(company) LIKE ? OR lower(title) LIKE ? OR lower(COALESCE(description, '')) LIKE ?)")
                params += [term_q, term_q, term_q]
        else:
            q = f"%{query.lower()}%"
            clauses.append("(lower(company) LIKE ? OR lower(title) LIKE ? OR lower(COALESCE(description, '')) LIKE ?)")
            params += [q, q, q]

    if jd_keywords:
        if isinstance(jd_keywords, str):
            # Split on commas or semicolons
            keywords = [k.strip() for k in re.split(r"[,;]+", jd_keywords) if k.strip()]
        else:
            keywords = [k.strip() for k in jd_keywords if k.strip()]
        for kw in keywords:
            kw_pattern = f"%{kw.lower()}%"
            clauses.append("lower(COALESCE(description, '')) LIKE ?")
            params.append(kw_pattern)

    return clauses, params, order_by


def fetch_jobs(
    con: duckdb.DuckDBPyConnection,
    status: str | None = None,
    floor: float | None = None,
    segment: str | None = None,
    location: str | None = None,
    query: str | None = None,
    hours: int | None = None,
    jd_keywords: list[str] | str | None = None,
    date_filter: str | None = None,
    new_grad: bool = False,
    intern: bool = False,
) -> list[dict[str, Any]]:
    """`floor` hides QUEUED jobs below that score; jobs in any other state or saved jobs always show."""
    clauses, params, order_by = _job_filter(
        status, floor, segment, location, query, hours, jd_keywords, date_filter, new_grad, intern
    )
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    cur = con.execute(
        # had_referral, age_days and opened_at are derived here in one pass, so views never query per row.
        f"SELECT {_TS_AS_TEXT}, "
        f"dedup_key IN (SELECT dedup_key FROM ({_REACHED_SQL}) WHERE s = 'REFERRAL_HOLD') AS had_referral, "
        "CAST(floor((epoch(now()) - epoch(applied_at)) / 86400) AS INTEGER) AS age_days, "
        "(SELECT max(t.transitioned_at)::VARCHAR FROM state_transitions t "
        "WHERE t.triggered_by = 'tui-open' AND t.dedup_key = jobs_master.dedup_key) AS opened_at "
        f"FROM jobs_master {where} ORDER BY {order_by}",
        params,
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def count_tabs(con: duckdb.DuckDBPyConnection, **filters: Any) -> dict[str | None, int]:
    """Rows per tab (plus None for All) under the same narrowing filters the table uses.

    Limits: one COUNT per tab; fine at tens of thousands of rows, so no cache.
    """
    out: dict[str | None, int] = {}
    for tab in (*TAB_STATUSES, None):
        clauses, params, _ = _job_filter(tab, **filters)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        out[tab] = con.execute(f"SELECT count(*) FROM jobs_master {where}", params).fetchone()[0]
    return out


def list_segments(con: duckdb.DuckDBPyConnection) -> list[str]:
    return [r[0] for r in con.execute("SELECT DISTINCT segment FROM job_segments ORDER BY 1").fetchall()]


def list_ingest_dates(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Returns distinct discovered_at dates formatted as YYYY_MM_DD descending."""
    return [
        r[0]
        for r in con.execute(
            "SELECT DISTINCT strftime(discovered_at, '%Y_%m_%d') FROM jobs_master "
            "WHERE discovered_at IS NOT NULL ORDER BY 1 DESC"
        ).fetchall()
        if r[0]
    ]


def record_ingested_file(
    con: duckdb.DuckDBPyConnection,
    file_path: str,
    date_str: str,
    file_size: int = 0,
    mtime_epoch: float = 0.0,
    row_count: int = 0,
) -> None:
    """Record or update an ingested file in ingest_manifest."""
    con.execute(
        """INSERT INTO ingest_manifest (file_path, date_str, file_size, mtime_epoch, row_count, ingested_at)
           VALUES (?, ?, ?, ?, ?, now())
           ON CONFLICT (file_path) DO UPDATE SET
               date_str = excluded.date_str,
               file_size = excluded.file_size,
               mtime_epoch = excluded.mtime_epoch,
               row_count = excluded.row_count,
               ingested_at = now()""",
        [file_path, date_str, file_size, mtime_epoch, row_count],
    )


def get_ingest_manifest_paths(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Return set of normalized absolute or repo-relative paths recorded in ingest_manifest."""
    return {r[0] for r in con.execute("SELECT file_path FROM ingest_manifest").fetchall() if r[0]}


def get_ingested_dates_manifest(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Return set of dates (YYYY_MM_DD) recorded in ingest_manifest."""
    return {r[0] for r in con.execute("SELECT DISTINCT date_str FROM ingest_manifest").fetchall() if r[0]}


def recent_applied_companies(con: duckdb.DuckDBPyConnection, days: int = 30) -> set[str]:
    """Return normalized company names applied to within the last N days."""
    rows = con.execute(
        "SELECT DISTINCT company_norm FROM jobs_master "
f"WHERE status IN ('APPLIED', {', '.join(repr(s) for s in POSITIVE)}) "
        "AND company_norm IS NOT NULL "
        "AND applied_at IS NOT NULL "
        "AND epoch(applied_at) >= epoch(now()) - ? * 86400",
        [days],
    ).fetchall()
    return {str(r[0]) for r in rows if r[0]}


def rescore_queued(
    con: duckdb.DuckDBPyConnection,
    rules: dict[str, Any] | None = None,
    progress_callback: Any = None,
    with_audit: bool = False,
) -> int | tuple[int, dict[str, int]]:
    """Recompute score, archetype and resume for QUEUED jobs only. Resets manual 1/2/3 overrides."""
    import polars as pl

    from cockpit.normalizer import load_rules, score_job

    rules = rules or load_rules()
    rows = con.execute(
        "SELECT dedup_key, title, description, location, is_remote, company FROM jobs_master WHERE status = 'QUEUED'"
    ).fetchall()
    if not rows:
        return (0, {}) if with_audit else 0

    total_rows = len(rows)
    scored = []
    audit_counts: dict[str, int] = {}

    for idx, (key, title, desc, loc, remote, company) in enumerate(rows):
        if progress_callback and idx % 250 == 0:
            progress_callback(idx, total_rows)
        s = score_job(title, desc or "", rules, loc or "", bool(remote), company=company or "")
        scored.append((key, s.score, s.archetype.value, s.resume_path))
        if s.disqualified_reason:
            audit_counts[s.disqualified_reason] = audit_counts.get(s.disqualified_reason, 0) + 1

    if progress_callback:
        progress_callback(total_rows, total_rows)

    batch = pl.DataFrame(scored, schema=["dedup_key", "score", "arch", "path"], orient="row")
    con.register("rescored", batch.to_arrow())
    try:
        con.execute(
            "UPDATE jobs_master SET priority_score = r.score, resume_archetype = r.arch, resume_path = r.path "
            "FROM rescored r WHERE jobs_master.dedup_key = r.dedup_key"
        )
    finally:
        con.unregister("rescored")
    write_tmux_cache(con)
    return (len(scored), audit_counts) if with_audit else len(scored)


def rescore_shadow_all(
    con: duckdb.DuckDBPyConnection,
    only_unscored: bool = False,
    progress_callback: Any = None,
) -> int:
    """Run deterministic shadow-mode JD scoring across existing jobs_master rows.

    Preserves existing `ab_group` values and assigns a 50/50 `'control'`/`'scored'`
    split only when `ab_group` is NULL.
    """
    import polars as pl

    where = "WHERE match_score IS NULL" if only_unscored else ""
    rows = con.execute(
        f"SELECT dedup_key, title, description, ab_group FROM jobs_master {where}"
    ).fetchall()
    if not rows:
        return 0

    total_rows = len(rows)
    updates: list[tuple[str, float, str, int, str]] = []
    for idx, (key, title, desc, existing_group) in enumerate(rows):
        if progress_callback and idx % 250 == 0:
            progress_callback(idx, total_rows)
        res = score_job_description(title or "", desc or "")
        group = existing_group or assign_ab_group()
        updates.append((key, res.match_score, res.matched_skills_json, res.seniority_penalty, group))

    if progress_callback:
        progress_callback(total_rows, total_rows)

    batch = pl.DataFrame(
        updates,
        schema={
            "dedup_key": pl.String,
            "match_score": pl.Float64,
            "matched_skills": pl.String,
            "seniority_penalty": pl.Int32,
            "ab_group": pl.String,
        },
        orient="row",
    )
    con.register("shadow_rescored", batch.to_arrow())
    try:
        con.execute(
            "UPDATE jobs_master SET "
            "match_score = s.match_score, "
            "matched_skills = s.matched_skills, "
            "seniority_penalty = s.seniority_penalty, "
            "ab_group = COALESCE(jobs_master.ab_group, s.ab_group) "
            "FROM shadow_rescored s WHERE jobs_master.dedup_key = s.dedup_key"
        )
    finally:
        con.unregister("shadow_rescored")
    return len(updates)


def dry_run_shadow_score(
    con: duckdb.DuckDBPyConnection,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Score `limit` recent jobs in memory without writing to DuckDB, sorted descending."""
    rows = con.execute(
        "SELECT dedup_key, title, company, description FROM jobs_master "
        "ORDER BY discovered_at DESC NULLS LAST LIMIT ?",
        [limit],
    ).fetchall()
    results: list[dict[str, Any]] = []
    for key, title, company, desc in rows:
        res = score_job_description(title or "", desc or "")
        results.append(
            {
                "dedup_key": key,
                "title": title or "",
                "company": company or "",
                "match_score": res.match_score,
                "seniority_penalty": res.seniority_penalty,
                "matched_skills": res.matched_skills,
            }
        )
    results.sort(key=lambda item: item["match_score"], reverse=True)
    return results


def _positive_keys_sql() -> str:
    names = ", ".join(f"'{s}'" for s in POSITIVE)
    return f"SELECT dedup_key FROM state_transitions WHERE to_status IN ({names})"


def funnel_by(con: duckdb.DuckDBPyConnection, column: str) -> list[tuple[Any, ...]]:
    """(group, total, applied, positive, median apply latency in hours) per `column`."""
    if column not in {"resume_archetype", "site"}:
        raise ValueError(column)
    return con.execute(
        f"""SELECT COALESCE({column}, '?') AS grp, count(*) AS total,
                   count(*) FILTER (WHERE applied_at IS NOT NULL) AS applied,
                   count(*) FILTER (WHERE dedup_key IN ({_positive_keys_sql()})) AS positive,
                   median(date_diff('minute', discovered_at, applied_at)) / 60.0 AS latency_h
            FROM jobs_master GROUP BY 1 ORDER BY total DESC"""
    ).fetchall()


# One row per job ever applied to, with a flag for each stage it reached.
# "tailored" means a tailored resume exists for the job, not proof that it was the file sent.
_APPLIED_SQL = f"""
    WITH reached AS ({_REACHED_SQL})
    SELECT j.dedup_key, j.applied_at,
           j.tailored_resume_path IS NOT NULL AS tailored,
           bool_or(r.s = 'REFERRAL_HOLD') AS referral,
           bool_or(r.s IN ({", ".join(repr(s) for s in POSITIVE)})) AS screen,
           bool_or(r.s IN ('TECH_ROUND', 'FINAL_ROUND', 'OFFER')) AS tech,
           bool_or(r.s IN ('FINAL_ROUND', 'OFFER')) AS final,
           bool_or(r.s = 'OFFER') AS offer,
           epoch(j.applied_at) <= epoch(now()) - 14 * 86400 AS mature
    FROM jobs_master j JOIN reached r USING (dedup_key)
    WHERE j.applied_at IS NOT NULL
    GROUP BY ALL
"""


def _pct(part: int, whole: int) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def fetch_job_transitions(con: duckdb.DuckDBPyConnection, dedup_key: str) -> list[dict[str, Any]]:
    """One job's status history, oldest first, for the detail-pane timeline."""
    cur = con.execute(
        "SELECT from_status, to_status, triggered_by, notes, transitioned_at::VARCHAR AS transitioned_at "
        "FROM state_transitions WHERE dedup_key = ? ORDER BY transitioned_at, transition_id",
        [dedup_key],
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def applied_summary(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Totals for the APPLIED title bar.

    Contract: counts every job with an `applied_at`, whatever its status is now. Percentages are
    None when their denominator is zero. The screen rate uses only applications at least 14 days
    old ("mature"), because younger ones have not had time to get a reply.
    """
    total, week, tailored, referral, mature, screens = con.execute(
        f"""SELECT count(*), count(*) FILTER (WHERE epoch(applied_at) >= epoch(now()) - 7 * 86400),
                   count(*) FILTER (WHERE tailored), count(*) FILTER (WHERE referral),
                   count(*) FILTER (WHERE mature), count(*) FILTER (WHERE mature AND screen)
            FROM ({_APPLIED_SQL})"""
    ).fetchone()
    return {
        "total_applied": total,
        "applied_7d": week,
        "tailored_pct": _pct(tailored, total),
        "referral_pct": _pct(referral, total),
        "mature_14d_count": mature,
        "mature_14d_screens": screens,
        "mature_screen_rate_pct": _pct(screens, mature),
    }


def weekly_funnel_cohorts(con: duckdb.DuckDBPyConnection, weeks: int = 8) -> list[dict[str, Any]]:
    """The latest `weeks` application weeks, newest first, each with how far its jobs got.

    Contract: a job belongs to the Monday-start Pacific week it was applied in, and every later
    stage it reaches is counted in that same week. `mature_14d` and `screen_pct` cover only the
    cohort's applications that are at least 14 days old; `screen_pct` is None when there are none.
    """
    cur = con.execute(
        f"""SELECT CAST(date_trunc('week', timezone('America/Los_Angeles', applied_at)) AS DATE)::VARCHAR AS week,
                   count(*) AS applied, count(*) FILTER (WHERE tailored) AS tailored,
                   count(*) FILTER (WHERE referral) AS referral, count(*) FILTER (WHERE screen) AS screen,
                   count(*) FILTER (WHERE tech) AS tech, count(*) FILTER (WHERE final) AS final,
                   count(*) FILTER (WHERE offer) AS offer, count(*) FILTER (WHERE mature) AS mature_14d,
                   count(*) FILTER (WHERE mature AND screen) AS mature_screens
            FROM ({_APPLIED_SQL}) GROUP BY 1 ORDER BY 1 DESC LIMIT ?""",
        [weeks],
    )
    cols = [d[0] for d in cur.description]
    out = []
    for r in cur.fetchall():
        row = dict(zip(cols, r))
        row["screen_pct"] = _pct(row.pop("mature_screens"), row["mature_14d"])
        out.append(row)
    return out
