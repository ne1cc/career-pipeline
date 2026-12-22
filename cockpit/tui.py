from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

from rich.console import Group
from rich.markup import escape
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, Label, Markdown, Static
from textual.worker import Worker, WorkerState, get_current_worker

from cockpit import autofill, drafts, exporters, intel, macos, prefill as prefill_mod, titles
from cockpit.db import (
    DAILY_GOAL,
    DB_PATH,
    POSITIVE,
    TAB_STATUSES,
    count_tabs,
    applied_summary,
    dossier_counts,
    expire_stale_referral_holds,
    fetch_job_transitions,
    fetch_jobs,
    finish_intel,
    get_job,
    list_ingest_dates,
    list_segments,
    min_score,
    queue_intel,
    recent_applied_companies,
    record_open,
    restore_job_state,
    scoreboard,
    session,
    set_dismissed,
    set_job_note,
    set_resume_archetype,
    toggle_saved,
    transition_job_state,
    wa_first,
    weekly_funnel_cohorts,
)
from cockpit.imap_sync import sync_gmail_statuses
from cockpit.models import FunnelState
from cockpit.normalizer import REPO_ROOT, highlight_jd, linkedin_referral_url, load_rules, render_outreach, resolve_resume, score_job

DOSSIER_KEYS = ("dossiers_generating", "dossiers_regenerating", "dossiers_pending")
BULK_CONFIRM_OVER = 10  # marked jobs above this need a second G press
DOSSIER_POLL_S = 5.0  # catches dossiers written by other processes; in-process work refreshes immediately

# Tabs are exclusive stages (a job is in exactly one, except Saved/Dismissed flags); None is All.
TABS: list[str | None] = [*TAB_STATUSES, None]
TAB_LABELS = {"NEW": "New", "VIEWED": "Viewed", "SAVED": "Saved", "HOLD": "Hold", "APPLIED": "Applied",
              "INTERVIEWS": "Interviews", "CLOSED": "Closed", "DISMISSED": "Dismissed", None: "All"}
# Statuses a job may have and still be listed on a tab, so a mark knows whether the row leaves the view.
TAB_LISTS_STATUS: dict[str | None, set[str] | None] = {
    "NEW": {"QUEUED"}, "VIEWED": {"QUEUED"}, "SAVED": None, "HOLD": {"REFERRAL_HOLD", "REFERRAL_STALE"},
    "APPLIED": {"APPLIED"}, "INTERVIEWS": set(POSITIVE), "CLOSED": {"SKIPPED", "REJECTED"},
    "DISMISSED": None, None: None,
}

COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("fit", "Fit", 6),
    ("score", "Score", 8),
    ("company", "Company", 18),
    ("title", "Title", 34),
    ("location", "Location", 14),
    ("site", "Site", 8),
    ("archetype", "Archetype", 14),
    ("status", "Status", 8),
    ("match", "Match", 6),
)

# Visual palette and semantic style maps for the Flight Deck TUI theme.
LAYOUT_MODES: tuple[tuple[str, str], ...] = (
    ("split", "Split 65/35"),
    ("wide", "Wide JD 42/58"),
    ("table", "Table only"),
)
STATUS_STYLES: dict[str, Style] = {
    "NEW": Style(color="#38bdf8"),
    "APPLIED": Style(color="#34d399"),
    "OA_RECEIVED": Style(color="#fbbf24", bold=True),
    "PHONE_SCREEN": Style(color="#fbbf24", bold=True),
    "TECH_ROUND": Style(color="#fbbf24", bold=True),
    "FINAL_ROUND": Style(color="#fbbf24", bold=True),
    "OFFER": Style(color="#08101c", bgcolor="#34d399", bold=True),
    "REFERRAL_HOLD": Style(color="#c084fc"),
    "REFERRAL_STALE": Style(color="#f87171", bold=True),
    "SKIPPED": Style(color="#f87171", dim=True),
    "REJECTED": Style(color="#f87171", dim=True),
}
MODE_STYLES: dict[str, Style] = {
    "Ref": Style(color="#34d399", bold=True),
    "Tailored": Style(color="#38bdf8"),
    "Base": Style(color="#94a3b8"),
}
MUTED_CELL = Style(color="#94a3b8")
COMPANY_CELL = Style(color="#f1f5f9", bold=True)


def _fit_color(val: float) -> str:
    """Return hex color for a 0-5 AI fit score (green >=4.0, amber >=3.0, coral <3.0)."""
    if val >= 4.0:
        return "#34d399"
    return "#fbbf24" if val >= 3.0 else "#f87171"


def _score_color(val: float) -> str:
    """Return hex color for a 0-100 rule priority score (green >=85, sky >=70, slate <70)."""
    if val >= 85:
        return "#34d399"
    return "#38bdf8" if val >= 70 else "#94a3b8"


def _match_color(val: float) -> str:
    """Return hex color for a 0-100 shadow JD match score (green >=75, amber >=55, coral <55)."""
    if val >= 75:
        return "#34d399"
    return "#fbbf24" if val >= 55 else "#f87171"


def _row_cell_styles(r: dict[str, Any], tracking: bool) -> dict[str, Style]:
    """Compute per-column foreground styles for one job row without mutating stored cell strings.

    Contract:
    - Returns a mapping from column key to Rich Style for every styled column in the row.
    - Never raises on missing or None numeric fields; falls back to dim/muted styles.

    Limits: Applied only on non-cursor, non-dismissed rows inside CockpitTable._render_cell.
    """
    styles: dict[str, Style] = {
        "company": COMPANY_CELL,
        "location": MUTED_CELL,
        "site": MUTED_CELL,
        "archetype": MUTED_CELL,
    }
    # 1. Fit (or Age in Applied/Interviews tracking views)
    if tracking:
        age = r.get("age_days")
        if age is None:
            styles["fit"] = Style(dim=True)
        elif age <= 7:
            styles["fit"] = Style(color="#34d399")
        elif age <= 14:
            styles["fit"] = Style(color="#fbbf24")
        else:
            styles["fit"] = Style(color="#f87171")
    else:
        fit_val = r.get("fit_score")
        intel_st = r.get("intel_status")
        if fit_val is not None:
            styles["fit"] = Style(color=_fit_color(fit_val), bold=fit_val >= 4.0)
        elif intel_st in ("pending", "running") and r.get("is_saved"):
            styles["fit"] = Style(color="#fbbf24", bold=True)
        elif intel_st == "failed":
            styles["fit"] = Style(color="#f87171", bold=True)
        else:
            styles["fit"] = Style(dim=True)

    # 2. Score (or Apply Mode in tracking views)
    if tracking:
        styles["score"] = MODE_STYLES.get(apply_mode(r), MUTED_CELL)
    else:
        pscore = r.get("priority_score")
        if pscore is not None:
            styles["score"] = Style(color=_score_color(pscore), bold=pscore >= 85 or bool(r.get("is_saved")))
        else:
            styles["score"] = MUTED_CELL

    # 3. Status and shadow JD Match score
    status_label = shown(r.get("status"))
    if status_label in STATUS_STYLES:
        styles["status"] = STATUS_STYLES[status_label]
    match_val = r.get("match_score")
    if match_val is not None:
        styles["match"] = Style(color=_match_color(match_val), bold=match_val >= 75)
    else:
        styles["match"] = Style(dim=True)
    return styles


class NoteModal(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    NoteModal { align: center middle; background: rgba(8, 12, 22, 0.72); }
    #note-box { width: 64; height: auto; border: round #38bdf8; padding: 1 2; background: #151c2c; }
    #note-box Label { color: #e2e8f0; padding-bottom: 1; }
    """

    def __init__(self, prompt: str = "Referral contact / note", initial_value: str | None = None) -> None:
        super().__init__()
        self.prompt = prompt
        self.initial_value = initial_value or ""

    def compose(self) -> ComposeResult:
        with Vertical(id="note-box"):
            yield Label(f"{self.prompt} (Enter to save, Esc to cancel)")
            yield Input(value=self.initial_value, id="note")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


TITLES_AGY_TASK = (
    "Read ./context.md (your instructions) and ./job.md (the input data) in full, then reply exactly "
    "as context.md instructs. Do not run commands, write files, or ask questions."
)
TIER_COLORS = {"target": "green", "stretch": "yellow", "explore": "cyan", "out": "dim", titles.UNSORTED: "dim"}


class TitlesModal(ModalScreen[Any]):
    """Role breakdown of the current view.

    Contract: dismisses with a RoleGroup (show only its jobs), "ALL" (clear the role filter),
    "ASK" (ask the AI about this breakdown), "REGROUP" (rerun the AI), or None (close).
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("x", "cycle_tier", "Tier filter"),
        Binding("a", "ask", "Ask AI"),
        Binding("r", "regroup", "Regroup"),
        Binding("j", "down", "Down", show=False),
        Binding("k", "up", "Up", show=False),
    ]
    DEFAULT_CSS = """
    TitlesModal { align: center middle; background: rgba(8, 12, 22, 0.72); }
    #titles-box { width: 90%; height: 90%; border: round #38bdf8; padding: 1 2; background: #151c2c; }
    #titles-head { height: auto; padding: 0 0 1 0; }
    #titles-table { height: 1fr; }
    """

    def __init__(self, groups: list[titles.RoleGroup], view_label: str) -> None:
        super().__init__()
        self.groups = groups
        self.view_label = view_label
        self.tier_idx = 0  # 0 = all tiers, else index into titles.TIERS + 1

    def compose(self) -> ComposeResult:
        with Vertical(id="titles-box"):
            yield Static(id="titles-head")
            yield DataTable(id="titles-table", cursor_type="row", zebra_stripes=True)

    def on_mount(self) -> None:
        table = self.query_one("#titles-table", DataTable)
        table.add_column("Role", width=44, key="role")
        table.add_column("Tier", width=9, key="tier")
        table.add_column("Jobs", width=7, key="jobs")
        table.add_column("%", width=6, key="pct")
        table.add_column("Title variants", width=14, key="variants")
        self._fill()
        table.focus()

    def _fill(self) -> None:
        total = sum(g.count for g in self.groups) or 1
        tier = None if self.tier_idx == 0 else titles.TIERS[self.tier_idx - 1]
        shown = [g for g in self.groups if tier is None or g.tier == tier]
        totals = titles.tier_totals(self.groups)
        tier_line = " · ".join(f"[{TIER_COLORS[t]}]{t} {totals[t]}[/]" for t in titles.TIERS)
        self.query_one("#titles-head", Static).update(
            f"[b]Roles in view[/b] {escape(self.view_label)}: {total} jobs, {len(self.groups)} roles   {tier_line}\n"
            f"[dim]showing: {tier or 'all tiers'} · Enter: show these jobs (full table, same titles together) · x: tier filter · a: ask AI · r: regroup · Esc: close[/dim]"
        )
        table = self.query_one("#titles-table", DataTable)
        table.clear()
        table.add_row("[b]All roles[/b] (every job, sorted role → title)", "", str(total), "100%", "", key="__all__")
        for i, g in enumerate(shown):
            color = TIER_COLORS.get(g.tier, "dim")
            table.add_row(
                escape(g.role), f"[{color}]{g.tier}[/]", str(g.count), f"{100 * g.count / total:.1f}%", str(len(g.titles)), key=str(i)
            )
        self._shown = shown

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        self.dismiss("ALL" if key == "__all__" else self._shown[int(key)])

    def action_cycle_tier(self) -> None:
        self.tier_idx = (self.tier_idx + 1) % (len(titles.TIERS) + 1)
        self._fill()

    def action_down(self) -> None:
        self.query_one("#titles-table", DataTable).action_cursor_down()

    def action_up(self) -> None:
        self.query_one("#titles-table", DataTable).action_cursor_up()

    def action_ask(self) -> None:
        self.dismiss("ASK")

    def action_regroup(self) -> None:
        self.dismiss("REGROUP")

    def action_close(self) -> None:
        self.dismiss(None)


class AnswerModal(ModalScreen[None]):
    BINDINGS = [Binding("escape", "close", "Close"), Binding("q", "close", "Close", show=False)]
    DEFAULT_CSS = """
    AnswerModal { align: center middle; background: rgba(8, 12, 22, 0.72); }
    #answer-box { width: 80%; height: 85%; border: round #38bdf8; padding: 1 2; background: #151c2c; }
    """

    def __init__(self, question: str, answer: str) -> None:
        super().__init__()
        self.question, self.answer = question, answer

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="answer-box"):
            yield Markdown(f"**Q:** {self.question}\n\n{self.answer}\n\n*Esc to close*")

    def action_close(self) -> None:
        self.dismiss(None)


# Views that track sent applications: there the Fit and Score columns show Age and Mode instead.
def shown(status: str | None) -> str:
    """The word the cockpit displays for a stored status or view name.

    Contract: the stored value QUEUED (a scraped job nobody has acted on) is shown as NEW; every
    other value is shown as stored. Display only: the database and all queries keep QUEUED.
    """
    return "NEW" if status == "QUEUED" else (status or "")


OPENED_MARK = "↗"  # prefix on the Title of a job whose application page was already opened
TRACKING_VIEWS = ("APPLIED", "INTERVIEWS")
STAGES = (
    FunnelState.OA_RECEIVED,
    FunnelState.PHONE_SCREEN,
    FunnelState.TECH_ROUND,
    FunnelState.FINAL_ROUND,
    FunnelState.OFFER,
    FunnelState.REJECTED,
)


def apply_mode(row: dict[str, Any]) -> str:
    """How a job was applied to: via a referral, with a tailored resume, or with the base resume.

    Limits: "Tailored" means a tailored resume exists for the job, not proof that it was the file sent.
    """
    if row.get("had_referral"):
        return "Ref"
    return "Tailored" if row.get("tailored_resume_path") else "Base"


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.0f}%"


class StageMoveModal(ModalScreen[FunnelState | None]):
    """Pick the stage an application has reached: 1-6 chooses, Esc or q cancels."""

    BINDINGS = [
        *(Binding(str(n), f"pick({n})", stage.value, show=False) for n, stage in enumerate(STAGES, 1)),
        Binding("escape", "close", "Cancel"),
        Binding("q", "close", "Cancel", show=False),
    ]
    DEFAULT_CSS = """
    StageMoveModal { align: center middle; background: rgba(8, 12, 22, 0.72); }
    #stage-box { width: 46; height: auto; border: round #38bdf8; padding: 1 2; background: #151c2c; }
    """

    def __init__(self, company: str) -> None:
        super().__init__()
        self.company = company

    def compose(self) -> ComposeResult:
        with Vertical(id="stage-box"):
            yield Label(f"Move {self.company} to:")
            for n, stage in enumerate(STAGES, 1):
                yield Label(f"  {n}  {stage.value}")
            yield Label("Esc to cancel")

    def action_pick(self, n: int) -> None:
        self.dismiss(STAGES[n - 1])

    def action_close(self) -> None:
        self.dismiss(None)


class FunnelModal(ModalScreen[None]):
    """Read-only table of weekly application cohorts (rows from db.weekly_funnel_cohorts)."""

    BINDINGS = [Binding("escape", "close", "Close"), Binding("q", "close", "Close", show=False)]
    DEFAULT_CSS = """
    FunnelModal { align: center middle; background: rgba(8, 12, 22, 0.72); }
    #funnel-box { width: 96; height: auto; max-height: 85%; border: round #38bdf8; padding: 1 2; background: #151c2c; }
    #funnel-table { height: auto; }
    """
    HEADERS = ("Week", "Applied", "Tailored", "Ref", "Screen", "Tech", "Final", "Offer", "Mature 14d?", "Screen %")

    def __init__(self, cohorts: list[dict[str, Any]]) -> None:
        super().__init__()
        self.cohorts = cohorts

    def compose(self) -> ComposeResult:
        with Vertical(id="funnel-box"):
            yield Label("Weekly funnel by application week (Pacific). Screen % counts only applications 14+ days old. Esc to close")
            yield DataTable(id="funnel-table", cursor_type="row", zebra_stripes=True)

    def on_mount(self) -> None:
        table = self.query_one("#funnel-table", DataTable)
        table.add_columns(*self.HEADERS)
        for c in self.cohorts:
            mature = f"{c['mature_14d']}/{c['applied']}"
            table.add_row(c["week"], *(str(c[k]) for k in ("applied", "tailored", "referral", "screen", "tech", "final", "offer")), mature, _pct(c["screen_pct"]))

    def action_close(self) -> None:
        self.dismiss(None)


class HelpModal(ModalScreen[None]):
    """Categorized keyboard shortcut reference and color legend.

    Contract:
    - Displays all primary and secondary cockpit shortcuts grouped by workflow in an aligned grid.
    - Dismisses with None on Esc, q, or F1.

    Limits: Static reference table; keep in sync when adding new top-level bindings.
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close", show=False),
        Binding("f1", "close", "Close", show=False),
    ]
    DEFAULT_CSS = """
    HelpModal { align: center middle; background: rgba(8, 12, 22, 0.76); }
    #help-box {
        width: 94;
        max-width: 96%;
        height: auto;
        max-height: 92%;
        border: round #38bdf8;
        padding: 1 2;
        background: #151c2c;
        scrollbar-size: 1 1;
        scrollbar-background: #151c2c;
        scrollbar-color: #263248;
        scrollbar-color-hover: #38bdf8;
    }
    """

    SECTIONS: tuple[tuple[str, tuple[tuple[str, str, str, str], ...]], ...] = (
        (
            "Navigation & Layout",
            (
                ("j / k", "Move down / up", "d / u", "Half-page down / up"),
                ("g g / G", "Jump to top / bottom", "J / K", "Scroll JD pane down / up"),
                ("\\", "Cycle pane layout", "Click header", "Sort column (asc/desc/off)"),
            ),
        ),
        (
            "Triage & Multi-Select",
            (
                ("Space", "Toggle mark on row", "V", "Visual range select (j/k)"),
                ("Shift+↑/↓", "Extend selection", "Cmd/Shift+Clk", "Toggle / range select"),
                ("b / B", "Save job / Save view", "a / s / S", "Applied / Skip / Bulk skip"),
                ("x / h / m", "Dismiss / Hold / Stage", "n / z / Esc", "Note / Undo / Clear marks"),
            ),
        ),
        (
            "Filtering & Views",
            (
                ("f / F / Click", "Next / prev / pick tab", "C", "Clear all active filters"),
                ("? / / / w / D", "Search / Loc / JD / Date", "t / N / E", "72h / New grad / Intern"),
                ("H / T", "Cycle sheet / AI Titles", "", ""),
            ),
        ),
        (
            "Application, Dossiers & System",
            (
                ("o / O", "Open apply (fg / bg)", "P / A", "Prefill URL / Autofill form"),
                ("p / c", "Resume / Cover letter", "y / r", "Outreach / Referrals"),
                ("i / e / I / M", "Dossier / Edit / Re-eval", "X / 1·2·3", "Open folder / Archetype"),
                ("W / R / q", "Export xlsx / Sync / Quit", "F1", "Toggle this reference"),
            ),
        ),
    )

    def _build_renderable(self) -> Group:
        """Assemble the aligned Rich grid of shortcut sections and score legend."""
        items: list[Any] = [
            Text("Job Cockpit — Keyboard Reference", style="bold #38bdf8"),
            Text("─" * 86, style="#263248"),
        ]
        for heading, rows in self.SECTIONS:
            items.append(Text(""))
            items.append(Text(heading, style="bold #f8fafc"))
            grid = Table.grid(padding=(0, 1))
            grid.add_column(width=15, style="bold #38bdf8", no_wrap=True)
            grid.add_column(width=30, style="#cbd5e1", no_wrap=True)
            grid.add_column(width=15, style="bold #38bdf8", no_wrap=True)
            grid.add_column(width=28, style="#cbd5e1", no_wrap=True)
            for k1, d1, k2, d2 in rows:
                grid.add_row(f" {k1}", d1, k2, d2)
            items.append(grid)

        legend = Text()
        legend.append("\nScore Legend\n", style="bold #f8fafc")
        legend.append(" ■ Strong ", style="bold #34d399")
        legend.append("(Fit ≥4.0 · Score ≥85 · Match ≥75)   ", style="#94a3b8")
        legend.append("■ Mid ", style="bold #fbbf24")
        legend.append("(≥3.0 / ≥55)   ", style="#94a3b8")
        legend.append("■ Low / Alert\n\n", style="bold #f87171")
        legend.append("Press Esc, q, or F1 to close", style="#64748b")
        items.append(legend)
        return Group(*items)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="help-box"):
            yield Static(self._build_renderable())

    def action_close(self) -> None:
        self.dismiss(None)


class TabBar(Static):
    """Two-row header displaying clickable stage tabs (row 1) and active filter pills (row 2).

    Contract:
    - Exposes `tab_spans` as `(start_x, end_x)` content columns matching `TABS` indices.
    - Clicking inside a tab span on row 0 delegates to `app._select_tab(idx)`.

    Limits: Assumes single-line wrapping for row 1; tabs pushed past narrow terminals are not clickable.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.tab_spans: list[tuple[int, int]] = []

    def on_click(self, event: events.Click) -> None:
        if event.y != 0:
            return
        x = event.x - self.styles.padding.left
        for idx, (lo, hi) in enumerate(self.tab_spans):
            if lo <= x < hi:
                if hasattr(self.app, "_select_tab"):
                    self.app._select_tab(idx)
                event.stop()
                return


# Windows Terminal keeps Shift-click for its own text selection, so Alt-click (reported as meta) ranges there.
ALT_CLICK_SELECTS_RANGE = sys.platform == "win32"


class CockpitTable(DataTable):
    DEFAULT_CSS = """
    CockpitTable {
        background: #0d121d;
        scrollbar-size: 1 1;
        scrollbar-background: #0d121d;
        scrollbar-color: #263248;
        scrollbar-color-hover: #38bdf8;
    }
    CockpitTable > .datatable--header {
        background: #182235;
        color: #94a3b8;
        text-style: bold;
    }
    CockpitTable > .datatable--header-hover {
        background: #1f2c44;
        color: #f8fafc;
    }
    CockpitTable > .datatable--odd-row {
        background: #101624;
    }
    CockpitTable > .datatable--even-row {
        background: #0d121d;
    }
    CockpitTable > .datatable--cursor {
        background: #38bdf8;
        color: #000000;
        text-style: bold;
    }
    CockpitTable:focus > .datatable--cursor {
        background: #38bdf8;
        color: #000000;
        text-style: bold;
    }
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.highlighted_row_keys: set[Any] = set()
        self.marked_row_keys: set[str] = set()
        self.skipped_row_keys: set[str] = set()
        self.opened_row_keys: set[Any] = set()  # jobs whose application page was already opened: dimmed
        self.cell_styles: dict[tuple[Any, Any], Style] = {}
        self._suppress_click_select: bool = False

    def _next_live_row(self, step: int) -> int | None:
        """Nearest row in `step` direction whose key is not skipped (dismissed); None at the edge."""
        i = self.cursor_row + step
        while 0 <= i < self.row_count:
            if self.ordered_rows[i].key.value not in self.skipped_row_keys:
                return i
            i += step
        return None

    def action_cursor_down(self) -> None:
        if (i := self._next_live_row(1)) is not None:
            self.move_cursor(row=i)

    def action_cursor_up(self) -> None:
        if (i := self._next_live_row(-1)) is not None:
            self.move_cursor(row=i)

    def on_resize(self, event: Any) -> None:
        self.adjust_title_width(event.size.width)

    def adjust_title_width(self, total_width: int) -> None:
        if not self.columns or "title" not in self.columns:
            return
        fixed_sum = sum(width for key, _, width in COLUMNS if key != "title")
        padding_total = (len(self.columns) * 2) + 2
        avail = total_width - fixed_sum - padding_total
        new_width = max(34, avail)
        col = self.columns["title"]
        if col.width != new_width:
            col.width = new_width
            self.refresh(layout=True)

    def _get_row_style(self, row_index: int, base_style: Style) -> Style:
        style = super()._get_row_style(row_index, base_style)
        if 0 <= row_index < len(self.ordered_rows):
            row_key = self.ordered_rows[row_index].key
            keys = (row_key, getattr(row_key, "value", None))
            if any(k in self.opened_row_keys for k in keys):
                style += Style(dim=True)
            if row_key.value in self.marked_row_keys:
                return style + Style(bgcolor="dark_blue")
            if any(k in self.highlighted_row_keys for k in keys):
                return style + Style(bgcolor="grey23")
        return style

    def _render_cell(
        self,
        row_index: int,
        column_index: int,
        base_style: Style,
        width: int,
        cursor: bool = False,
        hover: bool = False,
    ) -> Any:
        """Apply per-cell semantic styles at render time while preserving raw string cell values.

        Contract:
        - Enhances `base_style` from `self.cell_styles[(row_key, col_key)]` for non-cursor, non-skipped body cells.
        - Delegates directly to `DataTable._render_cell` so Textual's cell cache keys on the combined style.

        Limits: Skips foreground overrides on cursor rows so cursor contrast stays uniform.
        """
        if not cursor and row_index >= 0 and column_index >= 0:
            row_key = self._row_locations.get_key(row_index)
            column_key = self._column_locations.get_key(column_index)
            if (
                row_key is not None
                and column_key is not None
                and row_key.value not in self.skipped_row_keys
                and (extra := self.cell_styles.get((row_key.value, column_key.value))) is not None
            ):
                base_style = base_style + extra
        return super()._render_cell(row_index, column_index, base_style, width, cursor=cursor, hover=hover)

    def _post_selected_message(self) -> None:
        if self._suppress_click_select:
            self._suppress_click_select = False
            return
        super()._post_selected_message()

    async def _on_click(self, event: events.Click) -> None:
        """Handle Cmd/Ctrl-click toggle, Shift-click (Alt-click on Windows) range, and plain click anchor reset."""
        meta = event.style.meta
        if "row" in meta and "column" in meta:
            row_index = meta["row"]
            column_index = meta["column"]
            if row_index >= 0 and self.show_cursor and self.cursor_type != "none":
                shift = event.shift or (event.meta and ALT_CLICK_SELECTS_RANGE)
                if event.meta or event.ctrl or shift:
                    # Suppress DataTable._on_click's RowSelected (runs after us in MRO) when we move cursor_coordinate.
                    self._suppress_click_select = True
                    self.call_later(setattr, self, "_suppress_click_select", False)
                    if hasattr(self.app, "_handle_row_click_select"):
                        self.app._handle_row_click_select(
                            row_index, shift=shift, toggle=bool(event.ctrl or (event.meta and not shift))
                        )
                    self.cursor_coordinate = Coordinate(row_index, column_index)
                    self._scroll_cursor_into_view(animate=True)
                    event.stop()
                    return
                if hasattr(self.app, "_handle_plain_row_click"):
                    self.app._handle_plain_row_click(row_index)


AUTOFILL_PROFILE_DIR = (
    Path.home() / "Library" / "Application Support" / "jobspy-cockpit" / "apply-profile"
    if sys.platform == "darwin"
    else Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "jobspy-cockpit" / "apply-profile"
)
BLOCKED_TEXT = {
    "captcha": "stopped at a CAPTCHA, solve it in the browser",
    "login": "site wants a login",
    "no-form": "no application form found (posting may be closed)",
}


def _default_autofill_worker(profile_dir: Path) -> autofill.AutofillWorker:
    """Build the real browser worker, creating its profile directory first."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    return autofill.AutofillWorker(profile_dir)


class JobCockpitApp(App[None]):
    CSS = """
    Screen {
        background: #0d121d;
    }
    #score {
        height: 1;
        padding: 0 1;
        background: #151c2c;
        color: #cbd5e1;
    }
    #tabs {
        height: 3;
        padding: 0 1;
        background: #111726;
        border-bottom: solid #263248;
    }
    #workspace {
        height: 1fr;
    }
    #table {
        width: 65%;
    }
    #detail-pane {
        width: 35%;
        border-left: solid #263248;
        background: #0f1523;
        padding: 1 2;
        scrollbar-size: 1 1;
        scrollbar-background: #0f1523;
        scrollbar-color: #263248;
        scrollbar-color-hover: #38bdf8;
    }
    #detail-pane:focus-within {
        border-left: solid #38bdf8;
    }
    #workspace.layout-wide #table {
        width: 42%;
    }
    #workspace.layout-wide #detail-pane {
        width: 58%;
    }
    #workspace.layout-table #table {
        width: 100%;
    }
    #workspace.layout-table #detail-pane {
        display: none;
    }
    Footer {
        background: #151c2c;
        color: #94a3b8;
    }
    FooterKey {
        background: #151c2c;
    }
    FooterKey .footer-key--key {
        background: #1e293b;
        color: #38bdf8;
        text-style: bold;
    }
    FooterKey .footer-key--description {
        background: #151c2c;
        color: #cbd5e1;
    }
    """
    BINDINGS = [
        # --- Navigation ---
        Binding("j", "down", "Move"),
        Binding("k", "up", "Up", show=False),
        Binding("d", "page_table(0.5)", "½PgDn", show=False),
        Binding("ctrl+d", "page_table(0.5)", "½PgDn", show=False),
        Binding("u", "page_table(-0.5)", "½PgUp", show=False),
        Binding("ctrl+u", "page_table(-0.5)", "½PgUp", show=False),
        Binding("ctrl+f", "page_table(1.0)", "PgDn", show=False),
        Binding("ctrl+b", "page_table(-1.0)", "PgUp", show=False),
        Binding("g,g", "top", "Top", show=False),
        Binding("G", "bottom", "Bottom", show=False),
        Binding("shift+g", "bottom", "Bottom", show=False),
        Binding("J", "scroll_jd(3)", "JD ↓", show=False),
        Binding("shift+j", "scroll_jd(3)", "JD ↓", show=False),
        Binding("K", "scroll_jd(-3)", "JD ↑", show=False),
        Binding("shift+k", "scroll_jd(-3)", "JD ↑", show=False),
        # --- Triage & Marks ---
        Binding("space", "toggle_mark", "Mark", show=False),
        Binding("V", "visual_mode", "Visual", show=False),
        Binding("shift+v", "visual_mode", "Visual", show=False),
        Binding("shift+down", "select_shift(1)", "Select ↓", show=False),
        Binding("shift+up", "select_shift(-1)", "Select ↑", show=False),
        Binding("escape", "clear_marks", "Clear marks", show=False),
        Binding("o", "stage(False)", "Open"),
        Binding("O", "stage(True)", "Open bg", show=False),
        Binding("b", "toggle_save", "Save"),
        Binding("B", "save_view", "Save view", show=False),
        Binding("a", "mark('APPLIED')", "Applied"),
        Binding("s", "mark('SKIPPED')", "Skip"),
        Binding("S", "skip_marked", "Skip marked", show=False),
        Binding("shift+s", "skip_marked", "Skip marked", show=False),
        Binding("x", "dismiss", "Dismiss"),
        Binding("h", "hold", "Hold", show=False),
        Binding("z", "undo", "Undo", show=False),
        Binding("n", "edit_note", "Note", show=False),
        # --- Filtering & Search ---
        Binding("f", "cycle_filter(1)", "Tab"),
        Binding("F", "cycle_filter(-1)", "Filter back", show=False),
        Binding("shift+f", "cycle_filter(-1)", "Filter back", show=False),
        Binding("question_mark", "search", "Search"),
        Binding("slash", "location", "Location"),
        Binding("C", "clear_filters", "Clear"),
        Binding("shift+c", "clear_filters", "Clear", show=False),
        Binding("t", "toggle_72h", "72h", show=False),
        Binding("N", "toggle_new_grad", "New grad", show=False),
        Binding("shift+n", "toggle_new_grad", "New grad", show=False),
        Binding("E", "toggle_intern", "Intern", show=False),
        Binding("shift+e", "toggle_intern", "Intern", show=False),
        Binding("D", "filter_date", "Date", show=False),
        Binding("w", "filter_jd_keywords", "JD Words", show=False),
        Binding("T", "titles", "Titles"),
        Binding("escape", "cancel_titles", "Cancel grouping", show=False),
        # --- Application & Docs ---
        Binding("p", "preview", "Preview", show=False),
        Binding("P", "prefill", "Prefill", show=False),
        Binding("shift+p", "prefill", "Prefill", show=False),
        Binding("A", "autofill", "Autofill", show=False),
        Binding("shift+a", "autofill", "Autofill", show=False),
        Binding("i", "open_dossier", "Dossier", show=False),
        Binding("e", "edit_dossier", "Edit (nvim)", show=False),
        Binding("v", "edit_dossier", "Nvim", show=False),
        Binding("I", "rerun_intel", "Re-eval", show=False),
        Binding("M", "generate_marked", "Dossiers", show=False),
        Binding("shift+m", "generate_marked", "Dossiers", show=False),
        Binding("c", "copy_cover_letter", "Cover", show=False),
        Binding("y", "yank", "Outreach", show=False),
        Binding("r", "referrals", "Referrals", show=False),
        Binding("X", "open_folder", "Folder", show=False),
        Binding("shift+x", "open_folder", "Folder", show=False),
        Binding("m", "move_stage", "Stage", show=False),
        Binding("1", "archetype('swe_backend')", "swe", show=False),
        Binding("2", "archetype('data_eng')", "data", show=False),
        Binding("3", "archetype('analytics_msba')", "analytics", show=False),
        # --- Layout & System ---
        Binding("backslash", "cycle_layout", "Layout"),
        Binding("H", "segment", "Sheet", show=False),
        Binding("shift+h", "segment", "Sheet", show=False),
        Binding("W", "export_xlsx", "Export", show=False),
        Binding("shift+w", "export_xlsx", "Export", show=False),
        Binding("R", "sync", "Sync mail", show=False),
        Binding("f1", "help", "Help"),
        Binding("q", "quit", "Quit"),
        Binding("alt+shift+j", "quit", "Quit", show=False),
        Binding("alt+j", "quit", "Quit", show=False),
    ]

    def __init__(
        self,
        db_path: Path = DB_PATH,
        export_dir: Path | None = None,
        career_ops_root: Path | None = None,
        model: str | None = None,
        generate: Callable[[str, str], str] | None = None,
        autofill_worker: Callable[[Path], Any] = _default_autofill_worker,
        repo_root: Path | None = None,
    ) -> None:
        super().__init__()
        self._autofill_factory = autofill_worker  # injectable so tests never launch a browser
        self._autofill: Any = None  # created on first use
        self._answers_hint_shown = False
        self._autofill_waiting: dict[str, str] = {}  # dedup_key -> company, waiting on a dossier
        self.repo_root = repo_root or REPO_ROOT
        self.db_path = db_path
        self.rules = load_rules()
        intel_cfg = self.rules.get("intel", {})
        self.export_dir = intel.resolve_export_dir(export_dir)
        self.career_ops_root = intel.resolve_career_ops_root(career_ops_root)
        self.model = model or intel_cfg.get("model")
        self.generate = generate
        self.rows: list[dict[str, Any]] = []
        self.sort_col: str | None = None
        self.sort_reverse: bool = False
        self.tab_idx = 0
        self.f_72h = self.f_new_grad = self.f_intern = False  # filters stacked on the current tab
        self._tab_counts: dict[str | None, int] = {}
        self.segment: str | None = None
        self.loc_query: str | None = None
        self.search_query: str | None = None
        self.jd_keywords: str | None = None
        self.date_filter: str | None = None
        self.undo_stack: list[tuple[str, dict[str, Any]]] = []
        self._last_selected_key: str | None = None
        self._score_base = ""
        self._last_dossier_counts: dict[str, int] = {}
        self.title_role: titles.RoleGroup | None = None  # drill-down from the Titles view
        self._view_rows: list[dict[str, Any]] = []  # current view before the role filter
        self._titles_cache: tuple[tuple[Any, ...], list[titles.RoleGroup]] | None = None
        self._title_roles: dict[str, str] = {}  # cleaned title -> role, from the last grouping
        self._titles_cancel: intel.CancelScope | None = None  # set while a grouping runs
        self._titles_regroup = False  # next grouping ignores the saved title -> role map
        self.marked: set[str] = set()
        self._selection_anchor: int | None = None
        self._visual_mode: bool = False
        self._bulk_confirm: frozenset[str] | None = None  # marked set awaiting a second G press
        self._dossier_wait: set[str] = set()  # jobs whose dossier this session is waiting on
        self._layout_idx: int = 0  # index into LAYOUT_MODES (split, wide JD, table-only)
        self._score_counts_markup: str = ""
        self._score_meta: str = ""

    def compose(self) -> ComposeResult:
        yield Static(id="score")
        yield TabBar(id="tabs")
        with Horizontal(id="workspace"):
            yield CockpitTable(id="table", cursor_type="row", zebra_stripes=True, cell_padding=1)
            with VerticalScroll(id="detail-pane"):
                yield Static(id="detail")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(CockpitTable)
        for key, label, width in COLUMNS:
            table.add_column(label, width=width, key=key)
        table.adjust_title_width(table.size.width)
        with session(self.db_path) as con:
            expire_stale_referral_holds(con)
            intel.reconcile_saved_jobs(con, self.export_dir)
        self._reload()
        self._kick_intel()
        self.set_interval(DOSSIER_POLL_S, self._poll_dossiers)

    def _shown_location(self, r: dict[str, Any]) -> str:
        location = r.get("location") or ""
        return wa_first(location) if (self.loc_query or "").strip().lower() == "wa" else location

    def _apply_sort(self) -> None:
        if not self.sort_col:
            return

        col = self.sort_col
        if self._tracking() and col in ("fit", "score"):
            # These two columns show Age and Mode here, so their headers sort by what is shown.
            def age(r: dict[str, Any]) -> int:
                return r["age_days"] if r.get("age_days") is not None else -1

            self.rows.sort(key=age if col == "fit" else apply_mode, reverse=self.sort_reverse)
        elif col == "fit":
            if self.sort_reverse:
                self.rows.sort(
                    key=lambda r: (r.get("fit_score") is not None, r.get("fit_score") or 0.0),
                    reverse=True,
                )
            else:
                self.rows.sort(
                    key=lambda r: (r.get("fit_score") is None, r.get("fit_score") or 0.0),
                    reverse=False,
                )
        elif col == "role":
            # Titles view order: role A→Z, then title, then company, so identical titles sit together.
            # Titles outside the last grouping sort under their own cleaned title.
            def role_key(r: dict[str, Any]) -> tuple[str, str, str]:
                t = titles.clean_title(r.get("title"))
                return (self._title_roles.get(t, t).lower(), t, (r.get("company") or "").lower())

            self.rows.sort(key=role_key, reverse=self.sort_reverse)
        elif col == "location":
            self.rows.sort(key=lambda r: self._shown_location(r).lower(), reverse=self.sort_reverse)
        elif col == "score":
            self.rows.sort(
                key=lambda r: (r.get("priority_score") if r.get("priority_score") is not None else 0.0),
                reverse=self.sort_reverse,
            )
        elif col == "match":
            if self.sort_reverse:
                self.rows.sort(
                    key=lambda r: (r.get("match_score") is not None, r.get("match_score") or 0.0),
                    reverse=True,
                )
            else:
                self.rows.sort(
                    key=lambda r: (r.get("match_score") is None, r.get("match_score") or 0.0),
                    reverse=False,
                )
        else:
            field_map = {
                "company": "company",
                "title": "title",
                "site": "site",
                "archetype": "resume_archetype",
                "status": "status",
            }
            field = field_map.get(col, col)
            self.rows.sort(
                key=lambda r: (r.get(field) or "").lower(),
                reverse=self.sort_reverse,
            )

    def _update_column_headers(self) -> None:
        table = self.query_one(CockpitTable)
        relabel = {"fit": "Age", "score": "Mode"} if self._tracking() else {}
        for key, base_label, _ in COLUMNS:
            base_label = relabel.get(key, base_label)
            if key in table.columns:
                col = table.columns[key]
                if self.sort_col == key:
                    arrow = "▼" if self.sort_reverse else "▲"
                    col.label = Text(f"{base_label} {arrow}")
                else:
                    col.label = Text(base_label)
        table.refresh()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        col_key = str(event.column_key.value)
        cur_job = self._job()
        cur_key = cur_job.get("dedup_key") if cur_job else None

        if self.sort_col == col_key:
            if col_key in ("score", "fit"):
                if self.sort_reverse:
                    self.sort_reverse = False
                else:
                    self.sort_col = None
                    self.sort_reverse = False
            else:
                if not self.sort_reverse:
                    self.sort_reverse = True
                else:
                    self.sort_col = None
                    self.sort_reverse = False
        else:
            self.sort_col = col_key
            self.sort_reverse = col_key in ("score", "fit")

        self._reload(preserve_key=cur_key)

    def _tracking(self) -> bool:
        return TABS[self.tab_idx] in TRACKING_VIEWS

    def _reload(self, row: int | None = None, preserve_key: str | None = None) -> None:
        tracking = self._tracking()
        with session(self.db_path) as con:
            narrow = dict(
                query=self.search_query, jd_keywords=self.jd_keywords, date_filter=self.date_filter,
                hours=72 if self.f_72h else None, new_grad=self.f_new_grad, intern=self.f_intern,
            )
            self.rows = fetch_jobs(con, TABS[self.tab_idx], min_score(), self.segment, self.loc_query, **narrow)
            self._tab_counts = count_tabs(
                con, floor=min_score(), segment=self.segment, location=self.loc_query, **narrow
            )
            self._recent_applied = recent_applied_companies(con, days=30)
            b = scoreboard(con)
            summary = applied_summary(con) if tracking else None
        self._view_rows = self.rows
        if self.title_role is not None:
            keep = self.title_role.titles
            self.rows = [r for r in self.rows if titles.clean_title(r.get("title")) in keep]
        self._apply_sort()
        table = self.query_one(CockpitTable)
        saved_x = table.scroll_x
        saved_y = table.scroll_y
        table.clear()
        table.highlighted_row_keys.clear()
        table.opened_row_keys.clear()
        table.cell_styles.clear()
        in_dismissed_view = TABS[self.tab_idx] == "DISMISSED"
        self.marked &= {r["dedup_key"] for r in self.rows}
        table.marked_row_keys = set(self.marked)
        # Dismissed rows are skipped by the cursor everywhere except the DISMISSED view, where they are the content.
        table.skipped_row_keys = set() if in_dismissed_view else {r["dedup_key"] for r in self.rows if r.get("dismissed")}
        self._update_column_headers()
        is_saved_filter = TABS[self.tab_idx] == "SAVED"
        target_row = row
        for idx, r in enumerate(self.rows):
            if preserve_key and r.get("dedup_key") == preserve_key:
                target_row = idx
            is_saved = bool(r.get("is_saved"))
            if is_saved and not is_saved_filter:
                table.highlighted_row_keys.add(r["dedup_key"])
            opened = bool(r.get("opened_at"))
            if opened:
                table.opened_row_keys.add(r["dedup_key"])
            for col_key, cell_style in _row_cell_styles(r, tracking).items():
                table.cell_styles[(r["dedup_key"], col_key)] = cell_style
            # Format Fit column: "…" if a saved job's dossier is pending/running, "4.2" if done, "!" if failed.
            # Unsaving leaves intel_status='pending', but the worker only claims saved jobs, so an
            # unsaved "…" would never resolve; show "—" instead.
            fit_val = r.get("fit_score")
            intel_st = r.get("intel_status")
            if fit_val is not None:
                fit_str = f"{fit_val:.1f}"
            elif intel_st in ("pending", "running") and is_saved:
                fit_str = "…"
            elif intel_st == "failed":
                fit_str = "!"
            else:
                fit_str = "—"

            score_str = self._score_cell(r, tracking)
            if tracking:
                fit_str = f"{r['age_days']}d" if r.get("age_days") is not None else "—"

            match_val = r.get("match_score")
            match_str = f"{match_val:.0f}" if match_val is not None else "—"
            title = f"{OPENED_MARK} {r['title']}" if opened else r["title"]
            cells = (
                fit_str, score_str, r["company"], title, self._shown_location(r),
                r["site"] or "", r["resume_archetype"], shown(r["status"]), match_str,
            )
            if r["dedup_key"] in table.skipped_row_keys:
                cells = tuple(Text(c, style="dim") for c in cells)
            table.add_row(*cells, key=r["dedup_key"])
        if self.rows:
            target_idx = min(target_row if target_row is not None else 0, len(self.rows) - 1)
            if row == 0 and preserve_key is None:
                table.move_cursor(row=0)
            else:
                table.move_cursor(row=target_idx, scroll=False)
                table.scroll_to(x=saved_x, y=saved_y, animate=False)
                table._scroll_cursor_into_view(animate=False)
        label = TAB_LABELS[TABS[self.tab_idx]].upper()
        sort_indicator = f" | sort:{self.sort_col}{'↓' if self.sort_reverse else '↑'}" if self.sort_col else ""
        jd_indicator = f" | jd:{self.jd_keywords}" if self.jd_keywords else ""
        date_indicator = f" | date:{self.date_filter}" if self.date_filter else ""
        date_indicator += f" | role:{self.title_role.role} ({len(self.rows)})" if self.title_role else ""
        counts = f"Applied: {b['applied_today']}/{DAILY_GOAL} today | Pos:{b['positive']}"
        goal_color = "#34d399" if b["applied_today"] >= DAILY_GOAL else "#38bdf8"
        counts_markup = (
            f"[bold {goal_color}]Applied: {b['applied_today']}/{DAILY_GOAL}[/][#94a3b8] today[/]"
            f" [#334155]│[/] [bold #34d399]Pos:{b['positive']}[/]"
        )
        if summary:
            counts = (
                f"Applied: {summary['total_applied']} | 7d: {summary['applied_7d']} | "
                f"Tailored: {_pct(summary['tailored_pct'])} | Referral: {_pct(summary['referral_pct'])} | "
                f"Screens: {summary['mature_14d_screens']} / {summary['mature_14d_count']} mature "
                f"({_pct(summary['mature_screen_rate_pct'])})"
            )
            counts_markup = f"[bold #38bdf8]{escape(counts)}[/]"
        self._score_counts_markup = counts_markup
        self._score_meta = (
            f"[{label} | sheet:{self.segment or 'all'} | loc:{self.loc_query or 'any'}{date_indicator} "
            f"| q:{self.search_query or 'none'}{jd_indicator}{sort_indicator}]"
        )
        self._score_base = f"{counts}   {self._score_meta}"
        self._render_score(b)
        self._render_tabs()
        self._show(table.cursor_row)

    def _render_score(self, counts: dict[str, int]) -> None:
        """Write the title bar: daily goal/metrics, context metadata, dossier status, and mode pills.

        Contract: `counts` carries the keys from db.dossier_counts; zero parts are omitted.
        Limits: relies on `_score_counts_markup` and `_score_meta` set by `_reload`; user strings are escaped.
        """
        self._last_dossier_counts = {k: counts.get(k, 0) for k in DOSSIER_KEYS}
        parts = [
            f"{n} {word}"
            for n, word in zip(self._last_dossier_counts.values(), ("generating", "regenerating", "queued"))
            if n
        ]
        dossiers = (
            f"   [bold #08101c on #fbbf24] Dossiers: {' · '.join(parts)} [/]"
            if parts
            else "   [#64748b]Dossiers: idle[/]"
        )
        if self._visual_mode:
            sel = f"   [bold #08101c on #38bdf8] VISUAL ({len(self.marked)}) [/]"
        elif self.marked:
            sel = f"   [bold #38bdf8]● {len(self.marked)} selected[/]"
        else:
            sel = ""
        layout_key, layout_label = LAYOUT_MODES[self._layout_idx]
        layout_tag = f"   [#94a3b8 on #1e293b] {layout_label} [/]" if layout_key != "split" else ""
        meta = f"   [#64748b]{escape(self._score_meta)}[/]" if self._score_meta else ""
        self.query_one("#score", Static).update(self._score_counts_markup + meta + dossiers + sel + layout_tag)

    def _score_cell(self, r: dict[str, Any], tracking: bool) -> str:
        """Format the Score cell text, including the ★ saved and ● marked prefixes."""
        base = apply_mode(r) if tracking else (f"★ {r['priority_score']:.0f}" if r.get("is_saved") else f"{r['priority_score']:.0f}")
        return f"● {base}" if r["dedup_key"] in self.marked else base

    def _sync_marks_to_table(self) -> None:
        """Update marked row styling, ● glyphs, and selection count without a DB reload.

        Contract: preserves scroll position and cursor; skips rows whose mark state is unchanged.
        """
        table = self.query_one(CockpitTable)
        tracking = self._tracking()
        prev_marked = table.marked_row_keys
        table.marked_row_keys = set(self.marked)
        for r in self.rows:
            key = r["dedup_key"]
            if (key in self.marked) != (key in prev_marked):
                cell = self._score_cell(r, tracking)
                if key in table.skipped_row_keys:
                    cell = Text(cell, style="dim")
                table.update_cell(key, "score", cell)
        table.refresh()
        self._render_score(self._last_dossier_counts)

    def _select_range(self, start_row: int, end_row: int, *, clear: bool = True) -> None:
        """Mark all live (non-dismissed) rows between `start_row` and `end_row` inclusive."""
        if not self.rows:
            return
        table = self.query_one(CockpitTable)
        lo = max(0, min(start_row, end_row))
        hi = min(len(self.rows) - 1, max(start_row, end_row))
        keys = {
            self.rows[i]["dedup_key"]
            for i in range(lo, hi + 1)
            if self.rows[i]["dedup_key"] not in table.skipped_row_keys
        }
        if clear:
            self.marked = keys
        else:
            self.marked |= keys
        self._sync_marks_to_table()

    def _handle_row_click_select(self, row_index: int, *, shift: bool, toggle: bool) -> None:
        """Handle Cmd/Ctrl-click and Shift-click multi-selection on table rows."""
        if not (0 <= row_index < len(self.rows)):
            return
        self._visual_mode = False
        if shift:
            anchor = self._selection_anchor if self._selection_anchor is not None else self.query_one(CockpitTable).cursor_row
            anchor = max(0, min(anchor, len(self.rows) - 1))
            self._selection_anchor = anchor
            self._select_range(anchor, row_index, clear=not toggle)
        elif toggle:
            cursor = self.query_one(CockpitTable).cursor_row
            if not self.marked and row_index != cursor:
                self.marked = {self.rows[cursor]["dedup_key"]}  # as in a file manager, the current row stays selected
            key = self.rows[row_index]["dedup_key"]
            self.marked ^= {key}
            self._selection_anchor = row_index
            self._sync_marks_to_table()

    def _handle_plain_row_click(self, row_index: int) -> None:
        """Plain click resets visual mode/marks (Finder-like) and anchors future Shift-clicks."""
        self._visual_mode = False
        self._selection_anchor = row_index
        if self.marked:
            self.marked.clear()
            self._sync_marks_to_table()

    def _on_dossier_change(self) -> None:
        """Full reload (keeps cursor/scroll) so both the counter and the Fit column reflect finished dossiers.

        Limits: skipped while a modal is open (its widgets would not be found); the next poll catches up.
        """
        if len(self.screen_stack) > 1:
            return
        cur_job = self._job()
        self._reload(self.query_one(DataTable).cursor_row, preserve_key=cur_job.get("dedup_key") if cur_job else None)

    def _poll_dossiers(self) -> None:
        """Timer hook: read counts off the UI thread so a busy DB lock never stalls the TUI."""
        self.run_worker(self._poll_dossiers_worker, thread=True, group="dossier-poll", exclusive=True, exit_on_error=False)

    def _poll_dossiers_worker(self) -> None:
        """Reload only when counts changed, so dossiers generated by another process (e.g. `cockpit intel`) show up."""
        try:
            with session(self.db_path) as con:
                counts = dossier_counts(con)
        except Exception:
            return  # DB briefly locked by another process; try again next tick.
        if counts != self._last_dossier_counts:
            self.call_from_thread(self._on_dossier_change)
        # Jobs whose form is waiting on a dossier: open the finished ones, report the failed.
        for key in list(self._autofill_waiting):
            try:
                with session(self.db_path) as con:
                    row = get_job(con, key)
            except Exception:
                return
            status = row.get("intel_status") if row else "failed"
            if status in ("done", "failed"):
                self.call_from_thread(self._autofill_ready, key, status)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """App keys stay inert while a pop-up is open, so e.g. `s` in the Titles table never skips
        the job behind it. Pop-ups own their keys through their own BINDINGS."""
        if action == "cancel_titles":
            return self._titles_cancel is not None
        if action == "clear_marks" and self._titles_cancel is not None:
            return False  # Esc belongs to the grouping cancel while it runs
        return len(self.screen_stack) == 1 or action == "quit"

    # ---- Titles view: AI role breakdown of the current view ----

    def _view_signature(self) -> tuple[Any, ...]:
        return (TABS[self.tab_idx], self.f_72h, self.f_new_grad, self.f_intern, self.segment, self.loc_query, self.search_query,
                self.jd_keywords, self.date_filter, len(self._view_rows))

    def _view_label(self) -> str:
        parts = [TAB_LABELS[TABS[self.tab_idx]].upper(), *self._active_flags(), f"loc:{self.loc_query or 'any'}"]
        parts += [f"{k}:{v}" for k, v in (("sheet", self.segment), ("q", self.search_query),
                                            ("jd", self.jd_keywords), ("date", self.date_filter)) if v]
        return "[" + " | ".join(parts) + "]"

    def _titles_generator(self, cancel: intel.CancelScope | None = None) -> Callable[[str, str], str]:
        if self.generate is not None:
            return self.generate
        # 1. Primary ([titles] provider/model), then fallback; a provider that can't start is skipped.
        cfg = self.rules.get("titles", {})
        clients = []
        for provider, model in (
            (cfg.get("provider"), cfg.get("model")),
            (cfg.get("fallback_provider"), cfg.get("fallback_model")),
        ):
            if provider is None and model is None and clients:
                continue
            try:
                client = intel.create_llm_client(
                    provider=provider, model_name=model, agy_task=TITLES_AGY_TASK, cancel=cancel
                )
            except intel.IntelUnavailable:
                continue
            clients.append((f"{provider or 'default'} {model or ''}".strip(), client))

        # 2. Sticky fallback: once the primary fails, the rest of the run uses the fallback.
        def fell_back(old: str, new: str, err: Exception) -> None:
            self.call_from_thread(self.notify, f"Titles: {old} failed ({err}); using {new}", severity="warning", timeout=8)

        return intel.fallback_chain(clients, fell_back)

    def action_titles(self) -> None:
        """Open the role breakdown for the current view; reuses the last grouping if the view is unchanged.
        Titles grouped in any earlier run (saved next to the database) are not sent to the AI again,
        so a view with no new titles opens without an AI call, also after a restart.
        Pressing T again while a grouping runs cancels it (same as Esc)."""
        if self._titles_cancel is not None:
            self.action_cancel_titles()
            return
        if self._titles_cache and self._titles_cache[0] == self._view_signature():
            self._show_titles(*self._titles_cache)
            return
        if not self._view_rows:
            self.notify("No jobs in this view.", severity="warning")
            return
        cancel = self._titles_cancel = intel.CancelScope()
        self.run_worker(lambda: self._titles_worker(cancel), thread=True, group="titles", exclusive=True, exit_on_error=False)

    def action_cancel_titles(self) -> None:
        """Esc / T while grouping: kill in-flight AI calls, skip the rest, show nothing."""
        cancel, self._titles_cancel = self._titles_cancel, None
        if cancel is not None:
            cancel.cancel()
            self.notify("Title grouping cancelled.", timeout=4)

    def _titles_worker(self, cancel: intel.CancelScope) -> None:
        try:
            sig, rows = self._view_signature(), list(self._view_rows)
            counts = titles.count_titles(rows)
            cfg = self.rules.get("titles", {})
            target, explore = cfg.get("target", titles.DEFAULT_TARGET), cfg.get("explore", titles.DEFAULT_EXPLORE)
            # 1. Saved roles from earlier runs; `r` (regroup) redoes this view's titles only.
            path, key = self.db_path.parent / "title_roles.json", titles.roles_key(target, explore)
            saved = titles.load_roles(path, key)
            regroup, self._titles_regroup = self._titles_regroup, False
            known = {} if regroup else saved
            # 2. Only titles never grouped before go to the AI.
            new = sum(1 for t in counts if t not in known)
            gen: Callable[[str, str], str] | None = None
            if new:
                batches = -(-new // titles.BATCH_SIZE)
                self.call_from_thread(
                    self.notify,
                    f"Grouping {new} new of {len(counts)} distinct titles from {len(rows)} jobs ({batches} AI call(s))… Esc or T to cancel",
                    timeout=8,
                )
                try:
                    gen = self._titles_generator(cancel)
                except intel.IntelUnavailable as e:
                    self.call_from_thread(self.notify, f"No LLM available: {e}", severity="error")
                    return

            def progress(d: int, n: int) -> None:
                if n > 1 and not cancel.cancelled:
                    self.call_from_thread(self.notify, f"Titles: {d}/{n} AI call(s) done", timeout=4)

            groups = titles.group_titles(
                counts,
                gen,
                target=target,
                explore=explore,
                on_batch=progress,
                stop=cancel,
                known=known,
            )
            if not cancel.cancelled:
                if new:
                    titles.save_roles(path, key, groups, saved)
                self.call_from_thread(self._show_titles, sig, groups)
        finally:
            self.call_from_thread(self._clear_titles_cancel, cancel)

    def _clear_titles_cancel(self, cancel: intel.CancelScope) -> None:
        if self._titles_cancel is cancel:
            self._titles_cancel = None

    def _show_titles(self, sig: tuple[Any, ...], groups: list[titles.RoleGroup]) -> None:
        self._titles_cache = (sig, groups)
        self._title_roles = {t: g.role for g in groups for t in g.titles}
        if len(self.screen_stack) > 1:
            self.notify("Titles ready: press T", timeout=6)
            return

        def done(result: Any) -> None:
            if result == "ALL":
                self.title_role = None
                self.sort_col, self.sort_reverse = "role", False
                self._reload(0)
            elif result == "REGROUP":
                self._titles_cache = None
                self._titles_regroup = True
                self.action_titles()
            elif result == "ASK":
                self._ask_titles(groups)
            elif isinstance(result, titles.RoleGroup):
                self.title_role = result
                self.sort_col, self.sort_reverse = "role", False
                self._reload(0)

        self.push_screen(TitlesModal(groups, self._view_label()), done)

    def _ask_titles(self, groups: list[titles.RoleGroup]) -> None:
        def asked(question: str | None) -> None:
            if question and question.strip():
                self.notify("Asking the AI…", timeout=6)
                self.run_worker(lambda: self._ask_worker(question.strip(), groups), thread=True,
                                group="titles-ask", exclusive=True, exit_on_error=False)

        self.push_screen(NoteModal("Ask the AI about this role breakdown (e.g. 'which roles are realistic for me?')"), asked)

    def _ask_worker(self, question: str, groups: list[titles.RoleGroup]) -> None:
        cfg = self.rules.get("titles", {})
        system = (
            "You are a job-search analyst helping an early-career candidate focus. You get a table of roles "
            "in the candidate's current filtered job view with EXACT job counts (do not recount or invent numbers) "
            f"and tiers. Candidate targets: {cfg.get('target', titles.DEFAULT_TARGET)}. "
            f"Explore (skills to learn): {cfg.get('explore', titles.DEFAULT_EXPLORE)}. "
            "Answer the question concisely in Markdown, citing roles and counts from the table."
        )
        user = f"View: {self._view_label()}\n\n{titles.summarize(groups)}\n\nQuestion: {question}"
        try:
            answer = self._titles_generator()(system, user).strip() or "(empty answer)"
        except Exception as e:
            self.call_from_thread(self.notify, f"AI error: {e}", severity="error")
            return
        self.call_from_thread(self.push_screen, AnswerModal(question, answer))

    def _job(self) -> dict[str, Any] | None:
        i = self.query_one(DataTable).cursor_row
        return self.rows[i] if 0 <= i < len(self.rows) else None

    def _show(self, index: int) -> None:
        """Render the structured Flight Deck detail pane for the highlighted job (or an actionable empty state).

        Contract:
        - Preserves literal labels (`Match:`, `Matched Skills:`) relied on by downstream assertions.
        - Escapes all user/scraped strings before inserting into Rich markup.

        Limits: Horizontal divider width is fixed at 44 columns so it fits standard split panes cleanly.
        """
        detail = self.query_one("#detail", Static)
        if not 0 <= index < len(self.rows):
            active = self._active_filter_tokens()
            if active:
                chips = "  ".join(f"[#08101c on #fbbf24] {escape(tok)} [/]" for tok in active)
                detail.update(
                    "[bold #f8fafc]No jobs match the current filters.[/]\n\n"
                    f"[#94a3b8]Active filters:[/] {chips}\n\n"
                    "[#64748b]Press [bold #38bdf8]C[/] to clear all filters, or [bold #38bdf8]f[/]/[bold #38bdf8]F[/] to switch tabs.[/]"
                )
            else:
                detail.update(
                    "[bold #f8fafc]No jobs in this view.[/]\n\n"
                    "[#64748b]Press [bold #38bdf8]f[/]/[bold #38bdf8]F[/] (or click a tab above) to switch views.[/]"
                )
            return
        r = self.rows[index]
        scored = score_job(
            r["title"],
            r["description"] or "",
            self.rules,
            r["location"] or "",
            bool(r["is_remote"]),
            company=r.get("company") or "",
        )
        matched = scored.matched
        highlighted_desc = highlight_jd(r["description"] or "", matched, self.rules)

        # 1. Hero header + status/warning badges
        badges: list[str] = []
        if r.get("is_saved"):
            badges.append("[bold #08101c on #fbbf24] ★ SAVED [/]")
        if r.get("opened_at"):
            badges.append("[#94a3b8 on #1e293b] ↗ OPENED [/]")
        if scored.disqualified_reason:
            badges.append(f"[bold #08101c on #f87171] {escape(scored.disqualified_reason)} [/]")
        if r.get("company_norm") in getattr(self, "_recent_applied", set()) and r.get("status") != "APPLIED":
            badges.append("[bold #08101c on #fbbf24] APPLIED <30d [/]")
        badge_str = ("  " + " ".join(badges)) if badges else ""

        # 2. Color-coded scorecard strip (Score/Fit/Match on row 1; YOE/JD on row 2 to avoid dangling wrap dividers)
        score_metrics: list[str] = []
        if r.get("priority_score") is not None:
            ps = r["priority_score"]
            score_metrics.append(f"[#64748b]Score:[/] [bold {_score_color(ps)}]{ps:.0f}[/]")
        if r.get("fit_score") is not None:
            fs = r["fit_score"]
            score_metrics.append(f"[#64748b]Fit:[/] [bold {_fit_color(fs)}]{fs:.1f}/5.0[/]")
        if r.get("match_score") is not None:
            ms = r["match_score"]
            pen = r.get("seniority_penalty") or 0
            pen_note = f" [#f87171](pen {pen})[/]" if pen else ""
            score_metrics.append(f"[#64748b]Match:[/] [bold {_match_color(ms)}]{ms:.0f}/100[/]{pen_note}")
        meta_metrics: list[str] = []
        if scored.required_yoe:
            meta_metrics.append(f"[#64748b]YOE:[/] [#e2e8f0]{scored.required_yoe}+ yrs[/]")
        jd_len = len((r["description"] or "").strip())
        # Stub JDs get fetched from the posting when saved; flag them so it's no surprise.
        if jd_len >= intel.MIN_JD_CHARS:
            meta_metrics.append(f"[#64748b]JD:[/] [#34d399]{jd_len / 1000:.1f}k chars[/]")
        else:
            meta_metrics.append("[bold #f87171]JD: missing (fetched on save)[/]")
        sep = "  [#334155]·[/]  "
        metric_lines = [sep.join(group) for group in (score_metrics, meta_metrics) if group]
        metrics_line = "\n".join(metric_lines)

        # 3. Parse shadow matched skills + timing/source metadata
        raw_matched_skills = r.get("matched_skills")
        shadow_skills: list[str] = []
        if isinstance(raw_matched_skills, str) and raw_matched_skills.strip():
            try:
                parsed = json.loads(raw_matched_skills)
                if isinstance(parsed, list):
                    shadow_skills = [str(s) for s in parsed]
            except json.JSONDecodeError:
                shadow_skills = [raw_matched_skills]
        elif isinstance(raw_matched_skills, list):
            shadow_skills = [str(s) for s in raw_matched_skills]
        shadow_skills_line = (
            f"[#64748b]Matched Skills:[/] [#34d399]{escape(', '.join(shadow_skills) or '—')}[/]\n"
            if r.get("match_score") is not None or shadow_skills
            else ""
        )
        posted_str = r.get("date_posted") or "—"
        raw_disc = str(r.get("discovered_at") or "")
        disc_str = raw_disc.split(".")[0].replace("T", " ") if raw_disc else ""
        source_folder = ""
        if len(raw_disc) >= 10 and raw_disc[:4].isdigit():
            ymd = raw_disc[:10].replace("-", "_")
            source_folder = f"results/{ymd[:7]}/{ymd}/"

        timing_parts = [f"[#64748b]Posted:[/] [#cbd5e1]{escape(posted_str)}[/]"]
        if disc_str:
            timing_parts.append(f"[#64748b]Seen:[/] [#94a3b8]{escape(disc_str)}[/]")
        if source_folder:
            timing_parts.append(f"[#64748b]Src:[/] [#94a3b8]{escape(source_folder)}[/]")
        timing_line = "  [#334155]·[/]  ".join(timing_parts)

        notes_line = f"[bold #fbbf24]Note:[/] [#fde68a]{escape(r['notes'])}[/]\n" if r.get("notes") else ""
        dossier_line = f"\n[#64748b]Dossier:[/] [#94a3b8]{escape(r['intel_path'])}[/]" if r.get("intel_path") else ""
        timeline = self._timeline(r)
        rule = "[#263248]────────────────────────────────────────────[/]"
        jd_rule = "[#263248]──[/] [bold #94a3b8]Job Description[/] [#263248]─────────────────────────[/]"
        matched_line = f"[#64748b]Matched:[/] [#38bdf8]{escape(', '.join(matched) or '—')}[/]"

        detail.update(
            f"[bold #f8fafc]{escape(r['title'])}[/]{badge_str}\n"
            f"[bold #38bdf8]{escape(r['company'])}[/]  [#475569]·[/]  [#cbd5e1]{escape(r['location'] or 'Location unspecified')}[/]\n"
            f"{metrics_line}\n"
            f"{rule}\n"
            f"{timing_line}\n"
            f"{notes_line}{timeline}"
            f"{matched_line}\n"
            f"{shadow_skills_line}"
            f"[#64748b]URL:[/] [#94a3b8]{escape(r['apply_url'])}[/]\n"
            f"[#64748b]Resume:[/] [#94a3b8]{escape(macos.posix_path(r['resume_path']))}[/]"
            f"{dossier_line}\n\n"
            f"{jd_rule}\n"
            f"{highlighted_desc}"
        )

    def _timeline(self, r: dict[str, Any]) -> str:
        """Markup for a job's status history (date, change, who made it, note), or "" if it has none.

        Limits: an unopened QUEUED job is skipped without a query; a locked database yields no timeline, not an error.
        """
        if r.get("status") == FunnelState.QUEUED.value and not r.get("opened_at"):
            return ""
        try:
            with session(self.db_path) as con:
                steps = fetch_job_transitions(con, r["dedup_key"])
        except Exception:
            return ""  # DB briefly locked by another process; the next highlight redraws it.
        lines: list[str] = []
        for t in steps:
            if t["triggered_by"] == "tui-open":
                ts = escape((t["transitioned_at"] or "")[:16])
                lines.append(f"  [#64748b]{ts}[/][#94a3b8]  opened[/]")
            else:
                ts = escape((t["transitioned_at"] or "")[:10])
                step_text = f"{shown(t['from_status']) or '—'} → {shown(t['to_status'])}  ({t['triggered_by']})"
                note_part = f"  [#fde68a]{escape(t['notes'])}[/]" if t.get("notes") else ""
                lines.append(f"  [#64748b]{ts}[/]  [#cbd5e1]{escape(step_text)}[/]{note_part}")
        return f"[#64748b]Timeline:[/]\n{chr(10).join(lines)}\n" if lines else ""

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "table" and self._visual_mode and self._selection_anchor is not None:
            self._select_range(self._selection_anchor, event.cursor_row, clear=True)
        self._show(event.cursor_row)
        cur_job = self._job()
        cur_key = cur_job.get("dedup_key") if cur_job else None
        if cur_key != self._last_selected_key:
            self._last_selected_key = cur_key
            self.query_one("#detail-pane", VerticalScroll).scroll_home(animate=False)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        # Enter inside a pop-up's table (e.g. picking a role in Titles) must not open the job behind it.
        if event.data_table.id == "table":
            if job := self._job():
                self._stage_one(job, False)

    def action_down(self) -> None:
        self.query_one(DataTable).action_cursor_down()

    def action_up(self) -> None:
        self.query_one(DataTable).action_cursor_up()

    def action_page_table(self, fraction: float) -> None:
        """Scroll the job table by a fraction of its visible height."""
        table = self.query_one(CockpitTable)
        steps = max(1, int(table.size.height * abs(fraction)))
        move = table.action_cursor_down if fraction > 0 else table.action_cursor_up
        for _ in range(steps):
            move()

    def action_top(self) -> None:
        """Jump to the first live row in the job table."""
        table = self.query_one(CockpitTable)
        for i, row in enumerate(table.ordered_rows):
            if row.key.value not in table.skipped_row_keys:
                table.move_cursor(row=i)
                return

    def action_bottom(self) -> None:
        """Jump to the last live row in the job table."""
        table = self.query_one(CockpitTable)
        for i in range(table.row_count - 1, -1, -1):
            if table.ordered_rows[i].key.value not in table.skipped_row_keys:
                table.move_cursor(row=i)
                return

    def action_scroll_jd(self, delta: int) -> None:
        pane = self.query_one("#detail-pane", VerticalScroll)
        pane.scroll_relative(y=delta, animate=False)

    def action_page_jd(self, fraction: float) -> None:
        pane = self.query_one("#detail-pane", VerticalScroll)
        magnitude = max(1, int(pane.size.height * abs(fraction)))
        lines = magnitude if fraction > 0 else -magnitude
        pane.scroll_relative(y=lines, animate=False)

    def _targets(self) -> list[dict[str, Any]]:
        """Marked rows in table order, or just the cursor row when nothing is marked."""
        if self.marked:
            return [r for r in self.rows if r["dedup_key"] in self.marked]
        job = self._job()
        return [job] if job else []

    @staticmethod
    def _apply_target(job: dict[str, Any]) -> str:
        url = job["apply_url"]
        try:
            from cockpit import prefill as prefill_mod

            ats_target = prefill_mod.detect_ats(url)
            if ats_target:
                url = prefill_mod.build_prefill_url(ats_target, prefill_mod.read_candidate_profile())
        except Exception:
            pass
        return url

    def action_stage(self, background: bool) -> None:
        if self.marked:
            # shortcut: batch skips the resume-to-clipboard step (one clipboard slot), always opens background tabs
            targets = self._targets()
            for job in targets:
                macos.open_url(self._apply_target(job), background=True)
                self._record_view(job)
            self._visual_mode = False
            self._render_score(self._last_dossier_counts)
            self.notify(f"Opened {len(targets)} apply pages in background tabs")
        elif job := self._job():
            self._stage_one(job, background)

    def _stage_one(self, job: dict[str, Any], background: bool) -> None:
        if job:
            folder_p = job.get("folder_path") or (intel.job_folder_path(job, self.export_dir) if job.get("is_saved") else None)
            files = prefill_mod.application_files(job, Path(folder_p) if folder_p else None)
            resume_to_copy = str(files.resume or job["resume_path"])
            label = "Tailored resume" if files.tailored else "Resume"

            macos.copy_resume_path(resume_to_copy)
            macos.open_url(self._apply_target(job), background=background)
            self._record_view(job)
            self.notify(f"{label} path on clipboard — Cmd+Shift+G, Cmd+V, Enter")

    def _record_view(self, job: dict[str, Any]) -> None:
        """Log that the job's application page was opened, leaving its status and saved flag alone.

        Contract: writes one `tui-open` transition row, dims the row and prefixes its Title cell
        with `OPENED_MARK`. The job stays in the queue and also shows in the VIEWED view until
        saved (`b`), applied (`a`) or skipped (`s`).
        """
        key = job["dedup_key"]
        with session(self.db_path) as con:
            record_open(con, key)
        job["opened_at"] = job.get("opened_at") or "just now"
        table = self.query_one(CockpitTable)
        table.opened_row_keys.add(key)
        table.update_cell(key, "title", f"{OPENED_MARK} {job['title']}")

    def action_preview(self) -> None:
        if job := self._job():
            tailored = job.get("tailored_resume_path")
            if tailored and Path(tailored).is_file():
                macos.quicklook(tailored)
            else:
                macos.quicklook(job["resume_path"])

    def action_copy_cover_letter(self) -> None:
        if job := self._job():
            cl_path = job.get("cover_letter_path")
            if not (cl_path and Path(cl_path).is_file()):
                folder_p = job.get("folder_path") or intel.job_folder_path(job, self.export_dir)
                if Path(folder_p).exists():
                    cl_pdfs = list((Path(folder_p) / "exports").glob("*Cover_Letter*.pdf"))
                    if cl_pdfs and cl_pdfs[0].is_file():
                        cl_path = str(cl_pdfs[0])
                    else:
                        cl_md = Path(folder_p) / "03_cover_letter.md"
                        if cl_md.is_file():
                            cl_path = str(cl_md)
            if cl_path and Path(cl_path).exists():
                macos.copy_resume_path(cl_path)
                self.notify("Cover letter path on clipboard!")
            else:
                self.notify("No cover letter generated yet.", severity="warning")

    def action_open_folder(self) -> None:
        """Open job artifact folder(s) in Finder for marked rows or the cursor row."""
        targets = self._targets()
        if not targets:
            return
        opened = 0
        for job in targets:
            folder_p = Path(job.get("folder_path") or intel.job_folder_path(job, self.export_dir))
            if folder_p.exists():
                macos.open_file(folder_p)
                opened += 1
        if not opened:
            self.notify("Job folder not created on disk yet.", severity="warning")
        elif len(targets) > 1:
            self.notify(f"Opened {opened} job folder(s)")

    def action_prefill(self) -> None:
        if job := self._job():
            url = job.get("apply_url")
            if not url:
                self.notify("No apply URL for this job", severity="warning")
                return

            target = prefill_mod.detect_ats(url)
            if not target:
                self.notify(f"Could not parse apply URL: {url}", severity="warning")
                return

            prof = prefill_mod.read_candidate_profile()
            folder_p = Path(job.get("folder_path") or intel.job_folder_path(job, self.export_dir))
            files = prefill_mod.application_files(job, folder_p if folder_p.exists() else None)
            resume_file = files.resume
            cover_file = files.cover_text or files.cover_pdf

            fields = prefill_mod.build_prefill_fields(target, prof, resume_file=resume_file, cover_file=cover_file)
            prefill_url = prefill_mod.build_prefill_url(target, prof)
            rendered = prefill_mod.format_prefill_table(
                target, fields, resume_file=resume_file, cover_file=cover_file, prefill_url=prefill_url
            )

            try:
                macos.copy_to_clipboard(rendered)
                self.notify(f"Copied {target.ats.title()} prefill to clipboard! ({target.company_slug})", title="ATS Prefill")
            except Exception as e:
                self.notify(f"Prefill generated, copy error: {e}", severity="warning")

    def action_autofill(self) -> None:
        """Fill the current job's application form in a separate browser; never submits.

        Contract:
        - No apply URL → warning. Site not in `autofill.SUPPORTED` → opened in the everyday browser.
        - Otherwise queues one job on the lazily created worker and returns at once; the result
          arrives later through `_autofill_done`.
        Limits: a missing resume or answers file does not stop the fill; the user is told instead.
        """
        job = self._job()
        if not job:
            return
        # 1. No URL → nothing to open.
        url = job.get("apply_url")
        if not url:
            self.notify("No apply URL for this job", severity="warning")
            return
        self._record_view(job)
        # 2. Unsupported site → the everyday browser (already logged in), never the worker.
        target = autofill.target_for(url)
        if target is None or target.ats not in autofill.SUPPORTED:
            self.notify("No autofill for this site, opening it normally")
            macos.open_url(url)
            return
        # 3. Dossier first: queue it unless it is done, and open the form when it finishes.
        key = job["dedup_key"]
        company = job.get("company") or "job"
        with session(self.db_path) as con:
            status = queue_intel(con, key)
        if status != "done":
            self._autofill_waiting[key] = company
            self._kick_intel()
            self.notify(f"Dossier queued: {company}. The form opens when it is ready.")
            self._on_dossier_change()
            return
        self._start_autofill(key)

    def _autofill_ready(self, key: str, status: str) -> None:
        """UI thread: a waiting job's dossier finished (open its form) or failed (say so)."""
        company = self._autofill_waiting.pop(key, None)
        if company is None:
            return
        if status == "done":
            self._start_autofill(key)
        else:
            self.notify(f"{company}: dossier failed, press A to retry", severity="warning", timeout=10)

    def _llm(self) -> Callable[[str, str], str]:
        """The model client for drafts: the injected one, else the dossier provider's CLI."""
        if self.generate is not None:
            return self.generate
        ctx = intel.load_context(self.career_ops_root, model=self.model)
        return intel.create_llm_client(provider=ctx.provider, model_name=ctx.model)

    def _drafter_for(self, job: dict[str, Any], folder: Path) -> Callable[[str], str | None] | None:
        """Free-text drafter for one job, or None when its dossier cannot be read.

        The model client is created on first use, on the autofill thread, so the UI never waits.
        """
        def read(path: Path) -> str:
            try:
                return path.read_text("utf-8")
            except OSError:
                return ""

        dossier = read(Path(job.get("intel_path") or folder / "05_interview_dossier.md"))
        if not dossier:
            return None
        client: list[Callable[[str, str], str]] = []

        def generate(prompt: str, text: str) -> str:
            if not client:
                client.append(self._llm())
            return client[0](prompt, text)

        return drafts.make_drafter(
            generate,
            company=job.get("company") or "",
            title=job.get("title") or "",
            jd=job.get("description") or "",
            dossier=dossier,
            resume=read(self.career_ops_root / "cv.md"),
        )

    def _start_autofill(self, key: str) -> None:
        """Hand a job whose dossier is done to the browser worker (fresh row: the files are new)."""
        with session(self.db_path) as con:
            job = get_job(con, key)
        if not job or not job.get("apply_url"):
            return
        url = job["apply_url"]
        # 1. Resolve files, profile, answers (same folder lookup as action_prefill).
        folder_p = Path(job.get("folder_path") or intel.job_folder_path(job, self.export_dir))
        files = prefill_mod.application_files(job, folder_p if folder_p.exists() else None)
        cover_text = None
        if files.cover_text:
            try:
                cover_text = files.cover_text.read_text("utf-8")
            except OSError:
                pass
        answers_path = self.repo_root / "config" / "career_ops" / "config" / "answers.yml"
        if not answers_path.is_file() and not self._answers_hint_shown:
            self._answers_hint_shown = True
            self.notify("Eligibility questions stay blank until answers.yml exists "
                        "(copy answers.example.yml)", severity="warning", timeout=8)
        if self._autofill is None:
            self._autofill = self._autofill_factory(AUTOFILL_PROFILE_DIR)
        company = job.get("company") or "job"
        self._autofill.submit(
            url,
            prefill_mod.read_candidate_profile(self.repo_root),
            files.resume,
            files.cover_pdf,
            cover_text,
            autofill.load_answers(answers_path),
            lambda report: self._autofill_done(company, report),
            drafter=self._drafter_for(job, folder_p),
        )
        # 2. Say which resume goes up (or that none resolved; contact fields still get filled).
        which = ("tailored resume" if files.tailored else "base resume") if files.resume else "no resume found"
        self.notify(f"Autofill queued: {company} ({which})")

    def _autofill_done(self, company: str, report: autofill.FillReport) -> None:
        """Worker-thread callback: hop to the UI thread and report; silent if the app has exited."""
        if report.blocked:
            msg = BLOCKED_TEXT.get(report.blocked, report.blocked)
            args = (f"{company}: {msg}",)
            kw: dict[str, Any] = {"severity": "warning", "timeout": 10}
        else:
            args, kw = (f"{company}: {report.summary()}",), {"timeout": 10}
        try:
            self.call_from_thread(self.notify, *args, **kw)
        except Exception:  # app already exited
            pass

    def on_unmount(self) -> None:
        # Blocks up to 20 s (AutofillWorker.close joins) only if the browser is slow to quit.
        if self._autofill is not None:
            self._autofill.close()

    def action_yank(self) -> None:
        if job := self._job():
            folder_p = Path(job.get("folder_path") or intel.job_folder_path(job, self.export_dir))
            outreach_md = folder_p / "06_outreach_and_pitch.md"
            if outreach_md.is_file():
                macos.copy_to_clipboard(outreach_md.read_text("utf-8"))
                self.notify(f"Tailored outreach copied for {job['company']}")
            else:
                macos.copy_to_clipboard(render_outreach(job, self.rules))
                self.notify(f"Outreach copied for {job['company']}")

    def action_referrals(self) -> None:
        if job := self._job():
            macos.open_url(linkedin_referral_url(job["company"]))

    def action_open_dossier(self) -> None:
        """Open interview dossier(s) for marked rows or the cursor row."""
        targets = self._targets()
        if not targets:
            return
        opened = 0
        missing = 0
        for job in targets:
            path_str = job.get("intel_path")
            p = Path(path_str) if path_str else intel.dossier_path(job, self.export_dir)
            if p.exists():
                macos.open_file(p)
                opened += 1
            else:
                missing += 1
        if opened == 0:
            self.notify("Dossier not found on disk yet — press b or M to create.", severity="warning")
        elif len(targets) > 1:
            extra = f" ({missing} not created yet)" if missing else ""
            self.notify(f"Opened {opened} dossier(s){extra}")

    def action_edit_dossier(self) -> None:
        if job := self._job():
            path_str = job.get("intel_path")
            p = Path(path_str) if path_str else intel.dossier_path(job, self.export_dir)
            if not p.exists():
                folder_str = job.get("folder_path")
                folder = Path(folder_str) if folder_str else intel.job_folder_path(job, self.export_dir)
                p = folder if folder.exists() else None

            if p and p.exists():
                editor = macos.resolve_editor()
                try:
                    with self.suspend():
                        subprocess.run([editor, str(p)])
                except SuspendNotSupported:
                    subprocess.run([editor, str(p)])
            else:
                self.notify("Dossier not found on disk yet.", severity="warning")

    def _write_job_stubs(self, job: dict[str, Any]) -> bool:
        """Create a freshly saved job's folder with its posting and placeholder dossier.

        Contract:
        - Returns True when the folder exists afterwards; existing files are left untouched.
        - Returns False (and shows an error toast) when the folder cannot be created.
        """
        key = job["dedup_key"]
        job_folder = intel.job_folder_path(job, self.export_dir)
        out_file = job_folder / "05_interview_dossier.md"
        try:
            job_folder.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError) as e:
            self.notify(f"Cannot create job folder: {e}", severity="error")
            return False
        posting_file = job_folder / "00_job_posting.md"
        if not posting_file.exists():
            posting_file.write_text(
                f"---\ndedup_key: {key}\ncompany: \"{job.get('company')}\"\ntitle: \"{job.get('title')}\"\n"
                f"location: \"{job.get('location') or ''}\"\napply_url: \"{job.get('apply_url')}\"\n"
                f"priority_score: {job.get('priority_score', 0):.0f}\nfit_score: pending\n---\n\n"
                f"# {job.get('company')} — {job.get('title')}\n\n## Original Job Description\n\n{job.get('description') or 'No description provided.'}\n",
                "utf-8",
            )
        if not out_file.exists():
            out_file.write_text(intel.render_dossier(job), "utf-8")
        return True

    def _save_jobs(self, jobs: list[dict[str, Any]]) -> int:
        """Save every not-yet-saved job, write its stubs, and queue its dossier; returns how many were saved.

        Limits: never unsaves; one index rebuild for the whole batch.
        """
        saved = 0
        for job in jobs:
            if job.get("is_saved"):
                continue
            job_folder = intel.job_folder_path(job, self.export_dir)
            with session(self.db_path) as con:
                toggle_saved(con, job["dedup_key"], intel_path=str(job_folder / "05_interview_dossier.md"), folder_path=str(job_folder))
            if not self._write_job_stubs(job):
                break
            saved += 1
        if saved:
            with session(self.db_path) as con:
                intel.rebuild_index(con, self.export_dir)
            self._kick_intel()
        return saved

    def action_toggle_save(self) -> None:
        if self.marked:
            targets = self._targets()
            if not targets:
                return
            row = self.query_one(DataTable).cursor_row
            cur = self._job()
            unsaved = [j for j in targets if not j.get("is_saved")]
            if unsaved:
                n = self._save_jobs(unsaved)
                self.notify(f"Saved {n} job(s); generating dossiers in the background…")
            else:
                with session(self.db_path) as con:
                    for job in targets:
                        job_folder = intel.job_folder_path(job, self.export_dir)
                        toggle_saved(con, job["dedup_key"], intel_path=str(job_folder / "05_interview_dossier.md"), folder_path=str(job_folder))
                self.notify(f"Unsaved {len(targets)} job(s)")
            self.marked.clear()
            self._visual_mode = False
            self._selection_anchor = None
            self._reload(row, preserve_key=cur["dedup_key"] if cur else None)
            return
        if job := self._job():
            row = self.query_one(DataTable).cursor_row
            key = job["dedup_key"]
            if job.get("is_saved"):
                job_folder = intel.job_folder_path(job, self.export_dir)
                with session(self.db_path) as con:
                    toggle_saved(con, key, intel_path=str(job_folder / "05_interview_dossier.md"), folder_path=str(job_folder))
                self.notify(f"Unsaved {job['company']}")
            elif self._save_jobs([job]):
                self.notify(f"Saved job to {intel.job_folder_path(job, self.export_dir).name}")
            self._reload(row, preserve_key=key)

    def action_save_view(self) -> None:
        """Batch-save every job in the current filtered view and generate their dossiers."""
        todo = [r for r in self.rows if not r.get("is_saved")]
        if not todo:
            self.notify("Every job in this view is already saved.", severity="warning")
            return
        cur = self._job()

        # Each save costs one LLM run, so make the batch size explicit before committing to it.
        def done(answer: str | None) -> None:
            if (answer or "").strip().lower() not in ("y", "yes"):
                self.notify("Batch save cancelled.")
                return
            n = self._save_jobs(todo)
            self.notify(f"Saved {n} job(s); generating dossiers in the background…")
            self._reload(self.query_one(DataTable).cursor_row, preserve_key=cur["dedup_key"] if cur else None)

        self.push_screen(NoteModal(f"Save {len(todo)} job(s) in this view and generate {len(todo)} dossier(s)? (y/N)"), done)

    def _default_export_path(self) -> Path:
        """Build a descriptive default `.xlsx` path in `~/Downloads` reflecting active filters."""
        parts = [TABS[self.tab_idx] or "ALL"]
        if self.f_72h:
            parts.append("72h")
        if self.f_new_grad:
            parts.append("new_grad")
        if self.f_intern:
            parts.append("intern")
        if self.loc_query:
            parts.append(self.loc_query)
        if self.segment:
            parts.append(self.segment)
        if self.search_query:
            parts.append(self.search_query)
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", "_".join(parts)).strip("_") or "jobs"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return Path.home() / "Downloads" / f"cockpit_{slug}_{stamp}.xlsx"

    def _export_report_generator(self) -> Callable[[str, str], str]:
        if self.generate is not None:
            return self.generate
        # 1. Primary ([export_report] provider/model), then fallback; skip providers that can't start.
        cfg = self.rules.get("export_report", {})
        clients = []
        for provider, model in (
            (cfg.get("provider"), cfg.get("model")),
            (cfg.get("fallback_provider"), cfg.get("fallback_model")),
        ):
            if provider is None and model is None and clients:
                continue
            try:
                client = intel.create_llm_client(
                    provider=provider,
                    model_name=model,
                    agy_task=exporters.EXPORT_REPORT_AGY_TASK,
                )
            except intel.IntelUnavailable:
                continue
            clients.append((f"{provider or 'default'} {model or ''}".strip(), client))

        def fell_back(old: str, new: str, err: Exception) -> None:
            self.call_from_thread(
                self.notify,
                f"Export report: {old} failed ({err}); using {new}",
                severity="warning",
                timeout=8,
            )

        return intel.fallback_chain(clients, fell_back)

    def _export_report_worker(self, xlsx_path: Path) -> None:
        try:
            gen = self._export_report_generator()
            report_path = exporters.generate_export_strategy_report(
                xlsx_path,
                gen,
                career_ops_root=self.career_ops_root,
            )
        except Exception as exc:  # noqa: BLE001 - surface LLM/parse failures via toast
            self.call_from_thread(self.notify, f"Strategy report failed: {exc}", severity="error", timeout=10)
            return
        self.call_from_thread(self.notify, f"Strategy report saved to {report_path.name}", timeout=8)

    def action_export_xlsx(self) -> None:
        """Export marked jobs (or the entire current filtered list) to `.xlsx` and generate a strategy `.md` report."""
        rows_to_export = self._targets() if self.marked else list(self.rows)
        if not rows_to_export:
            self.notify("No jobs in current view to export.", severity="warning")
            return
        scope = "selected" if self.marked else "filtered"
        default_path = str(self._default_export_path())

        def done(path_str: str | None) -> None:
            if not path_str or not path_str.strip():
                return
            try:
                out = exporters.export_jobs_xlsx(rows_to_export, path_str.strip())
            except Exception as exc:
                self.notify(f"Export failed: {exc}", severity="error")
                return
            self.notify(f"Exported {len(rows_to_export)} {scope} jobs to {out.name}; generating strategy report…")
            self.run_worker(
                lambda: self._export_report_worker(out),
                thread=True,
                group="export_report",
                exclusive=False,
                exit_on_error=False,
            )

        self.push_screen(
            NoteModal(f"Export {len(rows_to_export)} {scope} jobs to .xlsx", initial_value=default_path),
            done,
        )

    def action_rerun_intel(self) -> None:
        targets = self._targets()
        if not targets:
            return
        keys = [j["dedup_key"] for j in targets]
        marks = ", ".join("?" for _ in keys)
        with session(self.db_path) as con:
            con.execute(f"UPDATE jobs_master SET intel_status = 'pending', fit_score = NULL WHERE dedup_key IN ({marks})", keys)
        label = targets[0]["company"] if len(targets) == 1 else f"{len(targets)} jobs"
        self.notify(f"Re-queued intel for {label}")
        cur = self._job()
        self._reload(self.query_one(DataTable).cursor_row, preserve_key=cur["dedup_key"] if cur else None)
        self._kick_intel()

    def action_toggle_mark(self) -> None:
        if job := self._job():
            self.marked ^= {job["dedup_key"]}
            self._reload(preserve_key=job["dedup_key"])
            self.query_one(CockpitTable).action_cursor_down()

    def action_visual_mode(self) -> None:
        """Toggle Vim-style Visual Line selection (`V`): anchors on cursor row and selects as `j`/`k` move."""
        if not self.rows:
            return
        table = self.query_one(CockpitTable)
        if self._visual_mode:
            self._visual_mode = False
            self._selection_anchor = None
            self.marked.clear()
            self._sync_marks_to_table()
            return
        self._visual_mode = True
        self._selection_anchor = table.cursor_row
        self._select_range(self._selection_anchor, table.cursor_row, clear=True)

    def action_select_shift(self, step: int) -> None:
        """Extend Finder-style range selection one live row up or down (`Shift+Up`/`Shift+Down`)."""
        if not self.rows:
            return
        table = self.query_one(CockpitTable)
        self._visual_mode = False
        if self._selection_anchor is None or not self.marked:
            self._selection_anchor = table.cursor_row
        if (nxt := table._next_live_row(step)) is not None:
            table.move_cursor(row=nxt)
        self._select_range(self._selection_anchor, table.cursor_row, clear=True)

    def action_clear_marks(self) -> None:
        changed = bool(self.marked or self._visual_mode)
        self._visual_mode = False
        self._selection_anchor = None
        if self.marked:
            self.marked.clear()
        if changed:
            self._sync_marks_to_table()

    def action_dismiss(self) -> None:
        """Marked rows (or the cursor row) become dismissed; if all already are, they are restored instead."""
        targets = self._targets()
        if not targets:
            return
        row = self.query_one(DataTable).cursor_row
        dismiss = not all(j.get("dismissed") for j in targets)
        with session(self.db_path) as con:
            set_dismissed(con, [j["dedup_key"] for j in targets], dismiss)
        self.marked.clear()
        self._visual_mode = False
        self._selection_anchor = None
        self._reload(row)
        self.query_one(CockpitTable).action_cursor_down()

    def action_skip_marked(self) -> None:
        targets = self._targets() if self.marked else []
        if not targets:
            self.notify("Nothing marked — use space to mark rows, or s to skip one.", severity="warning")
            return
        row = self.query_one(DataTable).cursor_row
        with session(self.db_path) as con:
            for job in targets:
                self.undo_stack.append((job["dedup_key"], transition_job_state(con, job["dedup_key"], FunnelState.SKIPPED, "tui")))
        self.marked.clear()
        self._visual_mode = False
        self._selection_anchor = None
        self.notify(f"Skipped {len(targets)} jobs (z undoes one at a time)")
        self._reload(row)

    def action_generate_marked(self) -> None:
        """Queue dossiers for every marked row (or the cursor row when none are marked).

        Contract: stars each job and queues its dossier via `queue_intel` (done ones are left
        alone); the 3-wide background worker does the generating. More than BULK_CONFIRM_OVER
        jobs needs a second G press with the same marks, since each is a model call on the
        owner's account. Marks are cleared once queued.
        """
        targets = self._targets()
        if not targets:
            return
        keys = frozenset(j["dedup_key"] for j in targets)
        # 1. Big batches: first press only warns.
        if len(keys) > BULK_CONFIRM_OVER and self._bulk_confirm != keys:
            self._bulk_confirm = keys
            self.notify(f"{len(keys)} dossiers = {len(keys)} model calls. Press G again to confirm.", severity="warning")
            return
        self._bulk_confirm = None
        # 2. Queue each; count the ones that already had a dossier.
        with session(self.db_path) as con:
            statuses = [queue_intel(con, k) for k in keys]
        have = statuses.count("done")
        row = self.query_one(DataTable).cursor_row
        self.marked.clear()
        self._visual_mode = False
        self._selection_anchor = None
        self.notify(f"Queued {len(keys) - have} dossiers ({have} already done). Generating 3 at a time.")
        self._reload(row)
        self._kick_intel()

    def action_edit_note(self) -> None:
        job = self._job()
        if not job:
            return
        key = job["dedup_key"]

        def done(note: str | None) -> None:
            if note is not None:
                with session(self.db_path) as con:
                    set_job_note(con, key, note.strip() or None)
                self._reload(self.query_one(DataTable).cursor_row, preserve_key=key)

        self.push_screen(
            NoteModal(f"Edit note for {job['company']} (blank clears)", initial_value=job.get("notes")),
            done,
        )

    def _mark(self, key: str, status: FunnelState, note: str | None = None) -> None:
        row = self.query_one(DataTable).cursor_row
        with session(self.db_path) as con:
            prev = transition_job_state(con, key, status, "tui", note)
        self.undo_stack.append((key, prev))
        listed = TAB_LISTS_STATUS[TABS[self.tab_idx]]
        still_listed = listed is None or status.value in listed
        self._reload(row + 1 if still_listed else row)

    def action_mark(self, status: str) -> None:
        target_status = FunnelState(status)
        if self.marked:
            targets = self._targets()
            if not targets:
                return
            row = self.query_one(DataTable).cursor_row
            with session(self.db_path) as con:
                for job in targets:
                    self.undo_stack.append((job["dedup_key"], transition_job_state(con, job["dedup_key"], target_status, "tui")))
            self.marked.clear()
            self._visual_mode = False
            self._selection_anchor = None
            self.notify(f"{shown(target_status.value)} {len(targets)} jobs (z undoes one at a time)")
            self._reload(row)
            return
        if job := self._job():
            self._mark(job["dedup_key"], target_status)

    def action_move_stage(self) -> None:
        """`m`: record the stage an applied job has reached, keeping the cursor where it was."""
        job = self._job()
        if not job:
            return
        if not job.get("applied_at"):
            self.notify("Mark it applied (a) first.", severity="warning")
            return
        key, row = job["dedup_key"], self.query_one(DataTable).cursor_row

        def done(stage: FunnelState | None) -> None:
            if stage is None:
                return
            with session(self.db_path) as con:
                prev = transition_job_state(con, key, stage, "tui")
            self.undo_stack.append((key, prev))
            self.notify(f"{job['company']} → {stage.value}")
            self._reload(row, preserve_key=key)

        self.push_screen(StageMoveModal(job["company"]), done)

    def action_funnel(self) -> None:
        """`V`: weekly cohort table of everything applied to."""
        with session(self.db_path) as con:
            cohorts = weekly_funnel_cohorts(con)
        self.push_screen(FunnelModal(cohorts))

    def action_hold(self) -> None:
        job = self._job()
        if not job:
            return

        def done(note: str | None) -> None:
            if note is not None:
                self._mark(job["dedup_key"], FunnelState.REFERRAL_HOLD, note or None)

        self.push_screen(NoteModal(), done)

    def action_undo(self) -> None:
        if not self.undo_stack:
            self.notify("Nothing to undo.", severity="warning")
            return
        key, snapshot = self.undo_stack.pop()
        with session(self.db_path) as con:
            restore_job_state(con, key, snapshot)
        self.notify(f"Restored status to {shown(snapshot['status'])}")
        self._reload(self.query_one(DataTable).cursor_row, preserve_key=key)

    def action_archetype(self, name: str) -> None:
        if job := self._job():
            key = job["dedup_key"]
            path = resolve_resume(self.rules["resumes"][name])
            with session(self.db_path) as con:
                set_resume_archetype(con, key, name, path)
            macos.copy_resume_path(path)
            self._reload(self.query_one(DataTable).cursor_row, preserve_key=key)

    def action_toggle_72h(self) -> None:
        self.f_72h = not self.f_72h
        self._reload(0)

    def action_toggle_new_grad(self) -> None:
        self.f_new_grad = not self.f_new_grad
        self._reload(0)

    def action_toggle_intern(self) -> None:
        self.f_intern = not self.f_intern
        self._reload(0)

    def _active_flags(self) -> list[str]:
        return [n for n, on in (("72h", self.f_72h), ("new-grad", self.f_new_grad), ("intern", self.f_intern)) if on]

    def _active_filter_tokens(self) -> list[str]:
        """Return all active filter labels (flags, field filters, and drilled-down role) in display order."""
        filters = [*self._active_flags()]
        filters += [
            f"{k}:{v}"
            for k, v in (
                ("sheet", self.segment),
                ("loc", self.loc_query),
                ("q", self.search_query),
                ("jd", self.jd_keywords),
                ("date", self.date_filter),
            )
            if v
        ]
        if self.title_role:
            filters.append(f"role:{self.title_role.role}")
        return filters

    def _select_tab(self, idx: int) -> None:
        """Switch directly to tab `idx` (used by mouse clicks on TabBar); ignores out-of-range or no-op clicks."""
        if 0 <= idx < len(TABS) and idx != self.tab_idx:
            self.tab_idx = idx
            self._reload(0)

    def action_cycle_filter(self, step: int = 1) -> None:
        """`f` moves to the next tab, `F` (step -1) to the previous one; both wrap around."""
        self.tab_idx = (self.tab_idx + step) % len(TABS)
        self._reload(0)

    def action_clear_filters(self) -> None:
        """Reset every active narrowing filter (`C`) and reload the current tab.

        Contract:
        - Clears boolean flags, text/date/segment filters, and any role drill-down.
        - Preserves the active tab and sort column; notifies if nothing was active.
        """
        if not self._active_filter_tokens():
            self.notify("No active filters to clear.", timeout=2)
            return
        self.f_72h = self.f_new_grad = self.f_intern = False
        self.segment = self.loc_query = self.search_query = self.jd_keywords = self.date_filter = None
        self.title_role = None
        self._reload(0)
        self.notify("Cleared all filters.", timeout=2)

    def action_cycle_layout(self) -> None:
        """Cycle the workspace split (`\\`): Split 65/35 → Wide JD 42/58 → Table only 100/0.

        Contract:
        - Swaps the layout CSS class on `#workspace`, refreshes the title column width, and updates the status bar.
        """
        workspace = self.query_one("#workspace", Horizontal)
        workspace.remove_class("layout-wide", "layout-table")
        self._layout_idx = (self._layout_idx + 1) % len(LAYOUT_MODES)
        key, label = LAYOUT_MODES[self._layout_idx]
        if key != "split":
            workspace.add_class(f"layout-{key}")
        table = self.query_one(CockpitTable)
        self.call_after_refresh(lambda: table.adjust_title_width(table.size.width))
        self._render_score(self._last_dossier_counts)
        self.notify(f"Layout: {label}", timeout=2)

    def action_help(self) -> None:
        """Open the categorized keyboard shortcut and color-legend modal (`F1`)."""
        self.push_screen(HelpModal())

    def _render_tabs(self) -> None:
        """Row 1: clickable stage tabs with counts; row 2: active filter pills + clear hint.

        Contract:
        - Records exact `(start, end)` column spans on `TabBar.tab_spans` matching `TABS`.
        - Includes all active filter tokens in plain rendered text.
        """
        tabs = Text()
        spans: list[tuple[int, int]] = []
        col = 0
        # 1. Render row 1 stage tabs and track click hitboxes
        for idx, tab in enumerate(TABS):
            count = self._tab_counts.get(tab, 0)
            name = TAB_LABELS[tab]
            start = col
            if idx == self.tab_idx:
                seg = f" {name} {count} "
                tabs.append(seg, style="bold #08101c on #38bdf8")
            elif count > 0:
                seg = f" {name} {count} "
                tabs.append(f" {name} ", style="#cbd5e1")
                tabs.append(f"{count} ", style="#64748b")
            else:
                seg = f" {name} {count} "
                tabs.append(seg, style="#475569")
            col += len(seg)
            spans.append((start, col))
            tabs.append(" ")
            col += 1

        # 2. Render row 2 active filter pills (or dim "none")
        filters = self._active_filter_tokens()
        tabs.append("\nFilters: ", style="#64748b")
        if filters:
            for i, tok in enumerate(filters):
                if i:
                    tabs.append(" ")
                tabs.append(f" {tok} ", style="bold #08101c on #fbbf24")
            tabs.append("   [C] clear", style="#64748b")
        else:
            tabs.append("none", style="#475569")

        tab_bar = self.query_one("#tabs", TabBar)
        tab_bar.tab_spans = spans
        tab_bar.update(tabs)

    def action_segment(self) -> None:
        with session(self.db_path) as con:
            options: list[str | None] = [None, *list_segments(con)]
        at = options.index(self.segment) if self.segment in options else 0
        self.segment = options[(at + 1) % len(options)]
        self._reload(0)

    def action_location(self) -> None:
        def done(value: str | None) -> None:
            if value is not None:
                self.loc_query = value.strip().lower() or None
                self._reload(0)

        self.push_screen(NoteModal("Filter by location, e.g. wa, seattle, remote (blank clears)"), done)

    def action_filter_date(self) -> None:
        with session(self.db_path) as con:
            recent_dates = list_ingest_dates(con)[:7]
        hint = f"e.g. {', '.join(recent_dates[:3])}" if recent_dates else "e.g. 2026_11_02 or 11/02"

        def done(value: str | None) -> None:
            if value is not None:
                self.date_filter = value.strip() or None
                self._reload(0)

        self.push_screen(NoteModal(f"Filter by ingest date ({hint}; blank clears)"), done)

    def action_search(self) -> None:
        def done(value: str | None) -> None:
            if value is not None:
                self.search_query = value.strip().lower() or None
                self._reload(0)

        self.push_screen(NoteModal("Search company, title, or keywords (e.g. 'analyst' or 'aws, python'; blank clears)"), done)

    def action_filter_jd_keywords(self) -> None:
        def done(value: str | None) -> None:
            if value is not None:
                self.jd_keywords = value.strip().lower() or None
                self._reload(0)

        self.push_screen(NoteModal("Filter by JD text keywords, comma-separated (e.g. 'master, business analytics'; blank clears)"), done)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state == WorkerState.ERROR and event.worker.error:
            self.notify(f"Background worker error: {event.worker.error}", severity="warning")

    def action_sync(self) -> None:
        self.notify("Syncing Gmail…")
        self.run_worker(self._sync, thread=True, exclusive=True, exit_on_error=False)

    def _sync(self) -> None:
        try:
            changes = sync_gmail_statuses(self.db_path)
        except Exception as e:
            self.call_from_thread(self.notify, str(e), severity="error")
            return
        self.call_from_thread(self._on_sync_finished, len(changes))

    def _on_sync_finished(self, changes_count: int) -> None:
        self.notify(f"Mail sync: {changes_count} status change(s)")
        cur_job = self._job()
        cur_key = cur_job.get("dedup_key") if cur_job else None
        self._reload(self.query_one(DataTable).cursor_row, preserve_key=cur_key)

    def _kick_intel(self) -> None:
        self.run_worker(self._run_intel_worker, thread=True, exclusive=True, exit_on_error=False)

    def _open_finished_dossiers(self) -> None:
        """Open each dossier in One Markdown once, as soon as it finishes generating.

        Contract: runs on the dossier worker thread. A job is noticed while its dossier is pending
        or running and opened when it turns 'done'; a failed one is dropped without opening.
        Limits: only dossiers this cockpit generated; ones written by `cockpit intel` are not opened.
        """
        try:
            with session(self.db_path) as con:
                rows = con.execute(
                    "SELECT dedup_key, intel_status, intel_path FROM jobs_master WHERE is_saved AND intel_status IS NOT NULL"
                ).fetchall()
        except Exception:
            return  # DB briefly locked; the next progress signal catches up.
        for key, status, path in rows:
            if status in ("pending", "running"):
                self._dossier_wait.add(key)
            elif key in self._dossier_wait:
                self._dossier_wait.discard(key)
                if status == "done" and path and Path(path).is_file():
                    macos.open_markdown(path)

    def _dossier_progress(self) -> None:
        """Worker-thread hook after each claim / finished job: open what finished, refresh the table."""
        self._open_finished_dossiers()
        self.call_from_thread(self._on_dossier_change)

    def _run_intel_worker(self) -> None:
        """Drain the intel queue in chunks of 5, refreshing the table after each chunk.

        Contract:
        - Returns silently when intel is not configured (no career-ops context or LLM client).
        - Surfaces runtime errors as warning toasts; never raises into Textual.

        Limits: stops early when the worker is cancelled (a newer kick replaced it); a chunk
        whose jobs all fail still counts as progress because failed jobs leave the queue.
        """
        try:
            ctx = intel.load_context(self.career_ops_root, model=self.model)
        except intel.IntelUnavailable:
            return
        except Exception:
            return

        generator = self.generate
        if generator is None:
            try:
                generator = intel.create_llm_client(provider=ctx.provider, model_name=ctx.model)
            except intel.IntelUnavailable:
                return

        worker = get_current_worker()
        done = 0
        try:
            # 1. Drain the whole queue, not just one batch of 5, so "queued" never gets stuck.
            #    Each batch moves its claimed jobs out of 'pending' (done or failed), so this ends;
            #    the round cap is a backstop against a job that keeps getting requeued.
            for _ in range(50):
                if worker.is_cancelled:
                    break
                intel.process_batch(
                    self.db_path,
                    ctx,
                    generator,
                    self.export_dir,
                    limit=5,
                    on_progress=self._dossier_progress,
                )
                with session(self.db_path) as con:
                    if not dossier_counts(con)["dossiers_pending"]:
                        break
        except intel.IntelUnavailable as e:
            self.call_from_thread(self.notify, f"Intel unavailable: {e}", severity="warning")
        except Exception as e:
            self.call_from_thread(self.notify, f"Intel background error: {e}", severity="warning")
