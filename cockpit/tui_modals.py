"""Modal screens and display formatters for the Job Cockpit TUI.

Contract:
- Provides all modal overlays (`NoteModal`, `TitlesModal`, `AnswerModal`, `StageMoveModal`, `FunnelModal`, `HelpModal`)
  plus shared status/mode formatting helpers (`shown`, `apply_mode`, `_pct`).
- Re-exported by `cockpit.tui` so existing imports keep working unchanged.
"""

from __future__ import annotations

from typing import Any

from rich.console import Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Label, Markdown, Static

from cockpit import titles
from cockpit.models import FunnelState

TITLES_AGY_TASK = (
    "Read ./context.md (your instructions) and ./job.md (the input data) in full, then reply exactly "
    "as context.md instructs. Do not run commands, write files, or ask questions."
)
TIER_COLORS = {"target": "green", "stretch": "yellow", "explore": "cyan", "out": "dim", titles.UNSORTED: "dim"}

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


def shown(status: str | None) -> str:
    """The word the cockpit displays for a stored status or view name.

    Contract: the stored value QUEUED (a scraped job nobody has acted on) is shown as NEW; every
    other value is shown as stored. Display only: the database and all queries keep QUEUED.
    """
    return "NEW" if status == "QUEUED" else (status or "")


def apply_mode(row: dict[str, Any]) -> str:
    """How a job was applied to: via a referral, with a tailored resume, or with the base resume.

    Limits: "Tailored" means a tailored resume exists for the job, not proof that it was the file sent.
    """
    if row.get("had_referral"):
        return "Ref"
    return "Tailored" if row.get("tailored_resume_path") else "Base"


def _pct(value: float | None) -> str:
    """Format an optional percentage value as a rounded integer percent, or '—' when None."""
    return "—" if value is None else f"{value:.0f}%"


class NoteModal(ModalScreen[str | None]):
    """Single-line input prompt modal (Enter submits value, Esc cancels with None)."""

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
        shown_groups = [g for g in self.groups if tier is None or g.tier == tier]
        totals = titles.tier_totals(self.groups)
        tier_line = " · ".join(f"[{TIER_COLORS[t]}]{t} {totals[t]}[/]" for t in titles.TIERS)
        self.query_one("#titles-head", Static).update(
            f"[b]Roles in view[/b] {escape(self.view_label)}: {total} jobs, {len(self.groups)} roles   {tier_line}\n"
            f"[dim]showing: {tier or 'all tiers'} · Enter: show these jobs (full table, same titles together) · x: tier filter · a: ask AI · r: regroup · Esc: close[/dim]"
        )
        table = self.query_one("#titles-table", DataTable)
        table.clear()
        table.add_row("[b]All roles[/b] (every job, sorted role → title)", "", str(total), "100%", "", key="__all__")
        for i, g in enumerate(shown_groups):
            color = TIER_COLORS.get(g.tier, "dim")
            table.add_row(
                escape(g.role), f"[{color}]{g.tier}[/]", str(g.count), f"{100 * g.count / total:.1f}%", str(len(g.titles)), key=str(i)
            )
        self._shown = shown_groups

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
    """Scrollable Markdown modal for displaying AI Q&A answers."""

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
                ("x / h / m", "Dismiss / Hold / Stage", "Esc / Ctrl+G", "Clear visual & marks"),
                ("n / z", "Edit note / Undo last", "", ""),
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
