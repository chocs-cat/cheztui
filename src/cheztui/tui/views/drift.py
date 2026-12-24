"""The Drift view's rows and detail (spec §6 Drift, *Rows and detail in the TUI*; DEC-34).

Each row shows its direction, status columns, target and tags. The detail
is a head (the target and the direction in words, the source, the default
fix), a rule and a body: chezmoi's diff, or a template's rendered output
with `t`. Bodies are read in one exclusive worker and kept per row until
the next refresh (DEC-6), each for the row value it was read with: a
refresh's row whose tags or source changed is read again, so a body is
always masked for the row on screen (DEC-34); `R` re-reads the one on screen unmasked, and the
clear text lives only in the pane (DEC-17, DEC-30). Reading, masking and
cutting are `ops.drift_body`'s; colouring and layout are here.
"""

from __future__ import annotations

from pathlib import Path

from textual.content import Content

from cheztui.ops import DIRECTION_LABELS, Direction, DriftRow, FileEntry, display_target
from cheztui.tui import keys
from cheztui.tui.keys import Key
from cheztui.tui.views.entry import (
    APPLY,
    EDIT,
    FIX,
    FORGET,
    FULL_DIFF,
    MERGE,
    MERGE_SELECTION,
    READD,
    TOGGLE,
    EntryView,
)

DIRECTION_STYLES: dict[Direction, str] = {
    "both": "$error",
    "you": "$warning",
    "src": "$success",
    "run": "$accent",
}
DIRECTION_WORDS: dict[Direction, str] = {
    "you": "you changed the target",
    "src": "the source changed",
    "both": "both sides changed",
    "run": "the script will run",
}


def direction_words(row: DriftRow) -> str:
    """The row's direction in words (spec §6 Detail head)."""
    return "the target was deleted" if row.columns[0] == "D" else DIRECTION_WORDS[row.direction]


APPLY_ALL = Key("A", "Apply all", (("A", "apply_all"),), palette=True)


class DriftView(EntryView[DriftRow]):
    NAME = "Drift"
    NUMBER = 1
    EMPTY = "✓ in sync"
    KEYS = (
        FIX,
        APPLY,
        READD,
        MERGE,
        EDIT,
        FULL_DIFF,
        TOGGLE,
        MERGE_SELECTION,
        FORGET,
        APPLY_ALL,
    )
    BINDINGS = keys.bindings(KEYS)

    # --- Rows (spec §6 Row) ---------------------------------------------------------

    def key(self, row: DriftRow) -> Path:
        return row.target

    def label(self, row: DriftRow) -> str:
        return display_target(row.target)

    def content(self, row: DriftRow) -> Content:
        """Direction, status columns, target, tags; the word carries the meaning (DEC-7)."""
        direction = DIRECTION_LABELS[row.direction].ljust(4)
        parts: list[Content | str] = [
            Content.styled(direction, DIRECTION_STYLES[row.direction]),
            f" {row.columns}  {self.label(row)}",
        ]
        if row.tags:
            parts += ["  ", Content.styled(" ".join(row.tags), "$text-muted")]
        return Content.assemble(*parts)

    # --- The head (spec §6 Detail head) ---------------------------------------------

    def head(self, row: DriftRow) -> Content:
        words = direction_words(row)
        source = display_target(row.source) if row.source is not None else "(none)"
        fix = row.default_fix + (" (overwrites your change)" if row.fix_overwrites else "")
        parts: list[Content | str] = [
            f"{self.label(row)}  {words}\nsource  {source}\nfix     {fix}"
        ]
        if self._revealed is not None:
            parts += ["  ", Content.styled("revealed", "$warning")]
        return Content.assemble(*parts)

    def item(self, row: DriftRow) -> DriftRow | FileEntry | None:
        return row

    # --- `t` (spec §6 Body: rendered) ------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "toggle_rendered":
            row = self.current()
            return row is not None and "tmpl" in row.tags
        if action == "apply_all":
            return self.cheztui.writing is None and self.has_rows
        return super().check_action(action, parameters)

    # --- The actions (spec §6 Drift, *Actions in the TUI*; DEC-35) ----------------------

    def action_apply_all(self) -> None:
        if not self.check_action("apply_all", ()):
            return
        writes = self.cheztui.writes
        every = list(self.rows or ())  # whatever the filter and selection show
        self.cheztui.start_write(lambda: writes.prepare_apply_all(every))

    def key_label(self, key: Key) -> str:
        if key is TOGGLE:
            return "Diff" if self.rendered else "Rendered"
        return key.label

    def action_toggle_rendered(self) -> None:
        row = self.current()
        if row is None or "tmpl" not in row.tags:
            return
        self._drop()
        self.rendered = not self.rendered
        self._render_detail()
