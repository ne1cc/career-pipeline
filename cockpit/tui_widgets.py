"""Reusable table/tab widgets and semantic Flight Deck style helpers for the Job Cockpit TUI.

Contract:
- Provides `TabBar`, `CockpitTable`, `COLUMNS`, `LAYOUT_MODES`, and color-tier helpers (`_fit_color`,
  `_score_color`, `_match_color`, `_row_cell_styles`).
- Re-exported by `cockpit.tui` so existing imports keep working unchanged.
"""

from __future__ import annotations

import sys
from typing import Any

from rich.style import Style
from textual import events
from textual.coordinate import Coordinate
from textual.widgets import DataTable, Static

from cockpit.tui_modals import apply_mode, shown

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
    """Job listing DataTable with live-row skipping, render-time cell colors, and Finder-style click select."""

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

    def invalidate_render_cache(self) -> None:
        """Flush row, cell, and line caches so row-style changes (visual/marks) repaint on the next frame."""
        self._row_render_cache.clear()
        self._cell_render_cache.clear()
        self._line_cache.clear()
        self._update_count += 1
        self.refresh()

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
                tui_mod = sys.modules.get("cockpit.tui")
                alt_range = getattr(tui_mod, "ALT_CLICK_SELECTS_RANGE", ALT_CLICK_SELECTS_RANGE)
                shift = event.shift or (event.meta and alt_range)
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
