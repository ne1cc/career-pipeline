from __future__ import annotations

import asyncio
import os
import tomllib
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from cockpit import db, normalizer, tui, tui_modals, tui_widgets


def test_connect_runs_schema_once_per_file_and_reruns_on_recreate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """connect() executes SCHEMA DDL once per DB file identity and re-runs if the file is replaced."""
    db_path = tmp_path / "cache_test.duckdb"
    db.reset_schema_cache()

    schema_runs = 0
    real_connect = duckdb.connect

    class SpyConnection:
        def __init__(self, inner: duckdb.DuckDBPyConnection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args, **kwargs):
            nonlocal schema_runs
            if sql == db.SCHEMA:
                schema_runs += 1
            return self._inner.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self._inner.close()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    monkeypatch.setattr(duckdb, "connect", lambda *a, **kw: SpyConnection(real_connect(*a, **kw)))

    # 1. First open runs SCHEMA; subsequent opens reuse the cached file identity.
    with db.session(db_path):
        pass
    with db.session(db_path):
        pass
    with db.session(db_path):
        pass
    assert schema_runs == 1

    # 2. Replacing the DB file on disk produces a new inode -> SCHEMA runs again.
    db_path.unlink()
    with db.session(db_path):
        pass
    assert schema_runs == 2


def test_load_rules_caches_by_mtime_and_isolates_mutations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """load_rules() avoids re-parsing unchanged TOML, isolates mutations, and invalidates on mtime change."""
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text('[display]\nmin_score = 40\n', encoding="utf-8")
    normalizer._RULES_CACHE.clear()

    loads = 0
    real_load = tomllib.load

    def spy_load(fp):
        nonlocal loads
        loads += 1
        return real_load(fp)

    monkeypatch.setattr(tomllib, "load", spy_load)

    first = normalizer.load_rules(rules_file)
    assert first["display"]["min_score"] == 40
    first["display"]["min_score"] = 999  # caller mutation must not poison cache

    second = normalizer.load_rules(rules_file)
    assert second["display"]["min_score"] == 40
    assert loads == 1

    # Bump content + mtime -> cache invalidates and reloads.
    rules_file.write_text('[display]\nmin_score = 55\n', encoding="utf-8")
    st = rules_file.stat()
    os.utime(rules_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third = normalizer.load_rules(rules_file)
    assert third["display"]["min_score"] == 55
    assert loads == 2


def test_esc_and_ctrl_g_clear_visual_even_when_detail_focused_and_modals_still_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Esc and Ctrl+G clear visual/marked rows regardless of focus while letting modals close on Esc."""
    monkeypatch.setattr(db, "TMUX_CACHE", tmp_path / "tmux.cache")
    db_path = tmp_path / "visual.duckdb"
    rows = [
        {
            "id": str(i),
            "site": "linkedin",
            "title": f"Software Engineer {i}",
            "company": f"Co{i}",
            "location": "Seattle, WA",
            "job_url": f"https://example.com/{i}",
            "job_url_direct": None,
            "description": "Python FastAPI Docker " * 8,
            "date_posted": "2026-12-16",
        }
        for i in range(4)
    ]
    with db.session(db_path) as con:
        db.upsert_jobspy_frame(con, pd.DataFrame(rows))

    async def drive() -> None:
        app = tui.JobCockpitApp(
            db_path,
            export_dir=tmp_path / "dossiers",
            career_ops_root=tmp_path / "career_ops",
            generate=lambda p, m: "# Dossier\n",
        )
        app._kick_intel = lambda: None
        async with app.run_test(size=(160, 40)) as pilot:
            # 1. Enter visual mode, render table to populate DataTable._row_render_cache, move focus to #detail-pane,
            #    then press Esc -> selection clears AND every rendered row drops dark_blue immediately.
            from textual.geometry import Region

            table = app.query_one(tui.CockpitTable)
            await pilot.press("V", "j", "j")
            await pilot.pause()
            assert app._visual_mode is True and len(app.marked) == 3
            def _is_marked_bg(seg) -> bool:
                bg = seg.style.bgcolor if seg.style else None
                return bg is not None and (bg.name in ("dark_blue", "#000087") or bg.number == 18 or bg.triplet == (0, 0, 135))

            # Force full row render cache population while rows 0..2 are marked.
            marked_lines = table.render_lines(Region(0, 0, table.size.width, table.size.height))
            assert any(_is_marked_bg(seg) for seg in marked_lines[1])

            app.query_one("#detail-pane").focus()
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert app._visual_mode is False and app.marked == set()
            cleared_lines = table.render_lines(Region(0, 0, table.size.width, table.size.height))
            for line in cleared_lines[1:4]:
                assert all(not _is_marked_bg(seg) for seg in line if seg.text)

            # 2. Ctrl+G also clears visual selection immediately (useful inside tmux).
            app.query_one(tui.CockpitTable).focus()
            await pilot.press("V", "j")
            await pilot.pause()
            assert app._visual_mode is True and len(app.marked) == 2

            await pilot.press("ctrl+g")
            await pilot.pause()
            assert app._visual_mode is False and app.marked == set()

            # 3. With marks active, opening HelpModal and pressing Esc closes the modal without wiping marks.
            await pilot.press("space", "f1")
            await pilot.pause()
            assert isinstance(app.screen, tui.HelpModal) and len(app.marked) == 1

            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, tui.HelpModal)
            assert len(app.marked) == 1

    asyncio.run(drive())


def test_tui_reexports_match_extracted_modules() -> None:
    """All extracted modals and widgets remain importable from cockpit.tui with identical objects."""
    for name in ("NoteModal", "TitlesModal", "AnswerModal", "StageMoveModal", "FunnelModal", "HelpModal", "shown", "apply_mode"):
        assert getattr(tui, name) is getattr(tui_modals, name)
    for name in ("TabBar", "CockpitTable", "COLUMNS", "LAYOUT_MODES", "_row_cell_styles"):
        assert getattr(tui, name) is getattr(tui_widgets, name)
