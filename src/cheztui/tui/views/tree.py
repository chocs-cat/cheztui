"""A view whose rows are a tree of targets (spec §6 Files, Adopt; DEC-48).

The list is the tree flattened to what is on screen: a directory's children
show only while it is open, or while the filter finds something in it, with the
directories above each match. The selection and the open directories are sets
of targets that outlive filtering and refreshes; only a row on screen that the
filter matches is acted on (DEC-48).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from cheztui.ops import display_target
from cheztui.tui.keys import Key
from cheztui.tui.views.base import RowList
from cheztui.tui.views.entry import EntryView

EXPAND = Key(
    "←/→",
    "Collapse or expand the directory; ← elsewhere goes to the directory above",
    (("right", "expand"), ("left", "collapse")),
    label="Open",
)


@dataclass(frozen=True)
class TreeNode:
    """A line of a tree."""

    target: Path
    depth: int
    parents: tuple[Path, ...]  # the directories above it, outermost first
    is_dir: bool


N = TypeVar("N", bound=TreeNode)


class TreeView(EntryView[N]):
    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.expanded: set[Path] = set()
        # While filtering, the directories above a match: worked out once per rebuild.
        self._above_matches: set[Path] = set()

    # --- What a view says about its nodes -------------------------------------------

    def is_entry(self, row: N) -> bool:
        """Whether an action can take it: not a line that only leads to others."""
        raise NotImplementedError

    def opened(self, target: Path) -> bool:
        """Whether the directory is open, the filter aside."""
        return target in self.expanded

    def set_open(self, row: N, on: bool) -> None:
        if on:
            self.expanded.add(row.target)
        else:
            self.expanded.discard(row.target)

    # --- Rows ------------------------------------------------------------------------

    def key(self, row: N) -> Path:
        return row.target

    def label(self, row: N) -> str:
        return display_target(row.target)

    def _open(self, row: N) -> bool:
        """Whether its children are on screen."""
        return row.target in self._above_matches if self.filter else self.opened(row.target)

    def _visible(self) -> tuple[N, ...]:
        rows = self.rows or ()
        if self.filter:
            matches = [n for n in rows if self._matches(n)]
            self._above_matches = {p for n in matches for p in n.parents}
            wanted = {n.target for n in matches} | self._above_matches
            return tuple(n for n in rows if n.target in wanted)
        return tuple(n for n in rows if all(map(self.opened, n.parents)))

    def _near(self, row: N) -> tuple[Path, ...]:
        """A row that left the screen gives the cursor to the closest directory above."""
        return (row.target, *reversed(row.parents))

    def targets(self) -> list[N]:
        """Entries only; a row shown as the way to a match isn't selected (DEC-48)."""
        chosen = [
            n
            for n in self.shown
            if self.is_entry(n) and n.target in self.selected and self._matches(n)
        ]
        if chosen:
            return chosen
        row = self.current()
        return [row] if row is not None and self.is_entry(row) else []

    def toggle_selected(self) -> None:
        row = self.current()
        if row is not None and self.is_entry(row):
            super().toggle_selected()

    # --- Opening and closing ---------------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        row = self.current()
        # The filter decides which directories are open, so nothing opens or closes under it.
        if action == "expand":  # also the key bar's, for both keys: a directory, open or not
            return row is not None and row.is_dir and not self.filter
        if action == "collapse":  # or up to the directory above, filter or not
            return row is not None and (
                bool(row.parents) or (row.is_dir and not self.filter and self._open(row))
            )
        return super().check_action(action, parameters)

    def key_label(self, key: Key) -> str:
        row = self.current()
        if key is EXPAND and row is not None and row.is_dir and self._open(row):
            return "Close"
        return super().key_label(key)

    def action_expand(self) -> None:
        row = self.current()
        if row is not None and row.is_dir and not self._open(row) and not self.filter:
            self.set_open(row, True)
            self._render_rows()

    def action_collapse(self) -> None:
        """Close the open directory under the cursor, else go to the one above."""
        row = self.current()
        if row is None:
            return
        if row.is_dir and not self.filter and self.opened(row.target):
            self.set_open(row, False)
            self._render_rows()
        elif row.parents:
            keys_shown = [n.target for n in self.shown]
            self.query_one(RowList).highlighted = keys_shown.index(row.parents[-1])
