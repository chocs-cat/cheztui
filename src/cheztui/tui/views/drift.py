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

from cheztui import ops
from cheztui.ops import DIRECTION_LABELS, Direction, DriftRow, FileEntry, display_target
from cheztui.tui import keys
from cheztui.tui.keys import Key
from cheztui.tui.views.entry import EntryView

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


TOGGLE = Key(
    "t",
    "Toggle the diff and the rendered output",
    (("t", "toggle_rendered"),),
    label="Rendered",
    palette=True,
)

# The actions, in key-bar order; M, x and A are in help and the palette only
# (spec §6 Drift, Keys and *Actions in the TUI*).
FIX = Key("enter", "Default fix for the row", (("enter", "fix"),), label="Fix", palette=True)
APPLY = Key("a", "Apply", (("a", "apply"),), label="Apply", palette=True)
READD = Key(
    "r",
    "Re-add (not on templates, directories, symlinks or deleted targets)",
    (("r", "re_add"),),
    label="Re-add",
    palette=True,
)
MERGE = Key(
    "m",
    "Merge in chezmoi's merge tool (not on directories, symlinks or rows with no target state)",
    (("m", "merge"),),
    label="Merge",
    palette=True,
)
EDIT = Key("e", "Edit source", (("e", "edit"),), label="Edit", palette=True)
FULL_DIFF = Key("d", "Full diff", (("d", "full_diff"),), label="Full diff", palette=True)
MERGE_SELECTION = Key(
    "M",
    "Merge through the selection, one chezmoi merge call",
    (("M", "merge_selection"),),
    palette=True,
)
FORGET = Key("x", "Forget", (("x", "forget"),), palette=True)
APPLY_ALL = Key("A", "Apply all", (("A", "apply_all"),), palette=True)

# What each write key prepares, over the targets or the current row (spec §6 *Prepare*).
TARGETS: dict[str, ops.Action] = {
    "apply": "apply",
    "re_add": "re-add",
    "forget": "forget",
    "merge_selection": "merge",
}
CURRENT: dict[str, ops.Action] = {"edit": "edit", "merge": "merge"}
WRITES = frozenset({*TARGETS, *CURRENT, "fix", "apply_all"})


class DriftView(EntryView[DriftRow]):
    NAME = "Drift"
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
        if action in WRITES or action == "full_diff":
            return self.can_write(action)
        return True

    # --- The actions (spec §6 Drift, *Actions in the TUI*; DEC-35) ----------------------

    def can_write(self, action: str) -> bool:
        """A key works when `ops.eligibility` admits a row it would take, and no
        write is being prepared or run (spec §6 Keys)."""
        if self.cheztui.writing is not None:
            return False
        if action in TARGETS:
            return any(ops.eligibility(TARGETS[action], r) is None for r in self.targets())
        row = self.current()
        if action in CURRENT:
            return row is not None and ops.eligibility(CURRENT[action], row) is None
        if action == "apply_all":
            return self.has_rows
        return row is not None  # enter, d

    def _prepare(self, action: str) -> None:
        if not self.can_write(action):
            return
        writes = self.cheztui.writes
        # The rows are taken now: a refresh landing while the plan is prepared
        # doesn't change what it names (spec §6 *Prepare*).
        if action in TARGETS:
            rows = self.targets()
            self.cheztui.start_write(lambda: writes.prepare(TARGETS[action], rows))
        elif action in CURRENT:
            row = self.current()
            assert row is not None
            self.cheztui.start_write(lambda: writes.prepare(CURRENT[action], [row]))
        elif action == "fix":
            rows = self.targets()
            self.cheztui.start_write(lambda: writes.prepare_defaults(rows))
        else:
            every = list(self.rows or ())  # whatever the filter and selection show
            self.cheztui.start_write(lambda: writes.prepare_apply_all(every))

    def action_fix(self) -> None:
        self._prepare("fix")

    def action_apply(self) -> None:
        self._prepare("apply")

    def action_re_add(self) -> None:
        self._prepare("re_add")

    def action_merge(self) -> None:
        self._prepare("merge")

    def action_edit(self) -> None:
        self._prepare("edit")

    def action_merge_selection(self) -> None:
        self._prepare("merge_selection")

    def action_forget(self) -> None:
        self._prepare("forget")

    def action_apply_all(self) -> None:
        self._prepare("apply_all")

    def action_full_diff(self) -> None:
        """`d`: chezmoi's own diff in the terminal (spec §6 `d`)."""
        row = self.current()
        if row is not None and self.can_write("full_diff"):
            self.cheztui.full_diff(row.target)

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
