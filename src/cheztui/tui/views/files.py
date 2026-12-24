"""The Files view: every managed entry as a tree (spec §6 Files; DEC-42, DEC-48).

The list is the tree flattened to what is on screen: a directory's children
show only while it is expanded, or while the filter finds something in it,
with the directories above each match. The selection and the expanded
directories are sets of targets that outlive filtering and refreshes; only a
row on screen that the filter matches is acted on (DEC-48).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from textual.content import Content

from cheztui.ops import DIRECTION_LABELS, FileEntry, display_target
from cheztui.tui import keys
from cheztui.tui.keys import Key
from cheztui.tui.views.base import ListDetail, RowList
from cheztui.tui.views.drift import DIRECTION_STYLES

EXPAND = Key(
    "←/→",
    "Collapse or expand the directory; ← elsewhere goes to the directory above",
    (("right", "expand"), ("left", "collapse")),
    label="Open",
)


@dataclass(frozen=True)
class Node:
    """A line of the tree: a managed entry, or a directory above one that isn't."""

    target: Path
    depth: int
    entry: FileEntry | None
    parents: tuple[Path, ...]  # the directories above it, outermost first
    is_dir: bool
    drifted_below: bool = False


def tree(entries: Sequence[FileEntry]) -> tuple[Node, ...]:
    """The entries depth first, each directory's children by name in code-point order."""
    managed = {e.target: e for e in entries}
    paths: dict[Path, tuple[str, ...]] = {}  # each node's parts under the destination
    for e in entries:
        parts = tuple(e.relative.split("/"))
        for depth in range(len(parts)):
            paths[e.target if depth == 0 else e.target.parents[depth - 1]] = parts[
                : len(parts) - depth
            ]
    ordered = sorted(paths, key=paths.__getitem__)
    above = {p for parts_of in ordered for p in parts_of.parents}
    drifted = {p for e in entries if e.row is not None for p in e.target.parents}
    nodes = []
    for path in ordered:
        depth = len(paths[path]) - 1
        entry = managed.get(path)
        nodes.append(
            Node(
                target=path,
                depth=depth,
                entry=entry,
                parents=tuple(reversed(path.parents[:depth])),
                is_dir=path in above or (entry is not None and entry.kind == "dir"),
                drifted_below=path in drifted,
            )
        )
    return tuple(nodes)


class FilesView(ListDetail[Node]):
    NAME = "Files"
    EMPTY = "nothing is managed"
    KEYS = (EXPAND,)
    BINDINGS = keys.bindings(KEYS)

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.expanded: set[Path] = set()

    @property
    def count(self) -> int | None:
        return None  # nothing here needs attention that Drift doesn't count (spec §4)

    def show_entries(self, entries: Sequence[FileEntry]) -> None:
        self.show_rows(tree(entries))

    def key(self, row: Node) -> Path:
        return row.target

    def label(self, row: Node) -> str:
        return display_target(row.target)

    def _open(self, row: Node) -> bool:
        """Whether its children are on screen."""
        if self.filter:
            return any(row.target in n.parents for n in self.shown)
        return row.target in self.expanded

    def content(self, row: Node) -> Content:
        """Indent, the directory's marker and the name; then the direction and tags
        of a drifted entry, a remove rule's mark, or a closed directory's drift."""
        marker = ("▾ " if self._open(row) else "▸ ") if row.is_dir else "  "
        parts: list[Content | str] = ["  " * row.depth, marker, row.target.name]
        entry = row.entry
        if entry is not None and entry.row is not None:
            direction = entry.row.direction
            parts += [
                "  ",
                Content.styled(DIRECTION_LABELS[direction], DIRECTION_STYLES[direction]),
                f" {entry.row.columns}",
            ]
            if entry.tags:
                parts += ["  ", Content.styled(" ".join(entry.tags), "$text-muted")]
        if entry is not None and entry.kind == "remove":
            parts += ["  ", Content.styled("removed by a rule", "$warning")]
        if row.drifted_below and not self._open(row):
            parts += ["  ", Content.styled("drifted inside", "$warning")]
        return Content.assemble(*parts)

    def head(self, row: Node) -> str:
        return self.label(row)

    def _visible(self) -> tuple[Node, ...]:
        rows = self.rows or ()
        if self.filter:
            matches = [n for n in rows if self._matches(n)]
            wanted = {n.target for n in matches} | {p for n in matches for p in n.parents}
            return tuple(n for n in rows if n.target in wanted)
        return tuple(n for n in rows if all(p in self.expanded for p in n.parents))

    def _near(self, row: Node) -> tuple[Path, ...]:
        """A row that left the screen gives the cursor to the closest directory above."""
        return (row.target, *reversed(row.parents))

    def targets(self) -> list[Node]:
        """Managed entries only; a row shown as the way to a match isn't selected (DEC-48)."""
        chosen = [
            n
            for n in self.shown
            if n.entry is not None and n.target in self.selected and self._matches(n)
        ]
        if chosen:
            return chosen
        row = self.current()
        return [row] if row is not None and row.entry is not None else []

    def toggle_selected(self) -> None:
        row = self.current()
        if row is not None and row.entry is not None:
            super().toggle_selected()

    # --- Expanding and collapsing ---------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        row = self.current()
        if action == "expand":  # also the key bar's: a directory, open or not
            return row is not None and row.is_dir
        if action == "collapse":
            return row is not None and (bool(row.parents) or (row.is_dir and self._open(row)))
        return True

    def key_label(self, key: Key) -> str:
        row = self.current()
        if key is EXPAND and row is not None and row.is_dir and self._open(row):
            return "Close"
        return key.label

    def action_expand(self) -> None:
        row = self.current()
        if row is not None and row.is_dir and not self._open(row) and not self.filter:
            self.expanded.add(row.target)
            self._render_rows()

    def action_collapse(self) -> None:
        """Close the open directory under the cursor, else go to the one above."""
        row = self.current()
        if row is None:
            return
        if row.is_dir and not self.filter and row.target in self.expanded:
            self.expanded.discard(row.target)
            self._render_rows()
        elif row.parents:
            keys_shown = [n.target for n in self.shown]
            self.query_one(RowList).highlighted = keys_shown.index(row.parents[-1])
