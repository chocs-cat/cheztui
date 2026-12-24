"""The Files view: every managed entry as a tree (spec §6 Files; DEC-42, DEC-48).

The list is the tree flattened to what is on screen: a directory's children
show only while it is expanded, or while the filter finds something in it,
with the directories above each match. chezmoi's own special files are a group
at the top, which only viewing and `e` take. The selection and the expanded
directories are sets of targets that outlive filtering and refreshes; only a
row on screen that the filter matches is acted on (DEC-48).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from textual.content import Content

from cheztui import ops
from cheztui.chezmoi import ChezmoiConfig
from cheztui.git import GitError
from cheztui.ops import DIRECTION_LABELS, FileEntry, display_target
from cheztui.special import SpecialFile
from cheztui.tui import keys
from cheztui.tui.keys import Key
from cheztui.tui.views.base import RowList
from cheztui.tui.views.drift import DIRECTION_STYLES, direction_words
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

READING = "reading…"

EXPAND = Key(
    "←/→",
    "Collapse or expand the directory; ← elsewhere goes to the directory above",
    (("right", "expand"), ("left", "collapse")),
    label="Open",
)
CONTENTS = Key(
    "v",
    "View a drifted entry's contents, or its diff again",
    (("v", "toggle_contents"),),
    label="View",
    palette=True,
)

EDIT_SOURCE = Key(
    "o",
    "Edit the source without applying",
    (("o", "edit_source"),),
    palette=True,
)

ATTRIBUTES = Key(
    "c",
    "Change attributes (private, executable, template, exact, …)",
    (("c", "attributes"),),
    palette=True,
)
DESTROY = Key(
    "X",
    "Destroy: delete it here, in the source and in chezmoi's state (asks you to type)",
    (("X", "destroy"),),
    palette=True,
)

IGNORE = Key(
    "i",
    "Ignore: chezmoi leaves it alone from now on; nothing is deleted",
    (("i", "ignore"),),
    palette=True,
)

GROUP = "chezmoi"  # the special files' group

# The kinds `chezmoi cat` prints.
_HAS_CONTENTS = frozenset({"file", "symlink", "script"})


@dataclass(frozen=True)
class Node:
    """A line of the tree: a managed entry, a directory above one that isn't, a
    special file, or the special files' group, whose target is the source root."""

    target: Path
    depth: int
    entry: FileEntry | None
    parents: tuple[Path, ...]  # the directories above it, outermost first
    is_dir: bool
    drifted_below: bool = False
    special: SpecialFile | None = None
    label: str = ""  # what the list shows; empty: the target's name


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


def group(root: Path, files: Sequence[SpecialFile]) -> tuple[Node, ...]:
    """The special files under their group, or nothing when there are none."""
    if not files:
        return ()
    top = Node(root, 0, None, (), is_dir=True, label=GROUP)
    return (
        top,
        *(Node(f.path, 1, None, (root,), False, special=f, label=f.relative) for f in files),
    )


class FilesView(EntryView[Node]):
    NAME = "Files"
    EMPTY = "nothing is managed"
    KEYS = (
        FIX,
        APPLY,
        READD,
        MERGE,
        EDIT,
        FULL_DIFF,
        TOGGLE,
        CONTENTS,
        EXPAND,
        MERGE_SELECTION,
        FORGET,
        ATTRIBUTES,
        DESTROY,
        IGNORE,
        EDIT_SOURCE,
    )
    BINDINGS = keys.bindings(KEYS)

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.expanded: set[Path] = set()
        # While filtering, the directories above a match: worked out once per rebuild.
        self._above_matches: set[Path] = set()
        # The head's commit line, per source, until the next refresh.
        self.commits: dict[Path, str] = {}

    @property
    def count(self) -> int | None:
        return None  # nothing here needs attention that Drift doesn't count (spec §4)

    def show_entries(
        self,
        entries: Sequence[FileEntry],
        special: tuple[Node, ...] = (),
        message: str | None = None,
    ) -> None:
        """The special files' group, then the tree. With `message`, chezmoi couldn't
        list its entries: the group stays usable, to put a broken file right."""
        if message is not None and not special:
            self.show_message(message)
        else:
            self.show_rows((*special, *tree(entries)), message)

    def key(self, row: Node) -> Path:
        return row.target

    def label(self, row: Node) -> str:
        return row.label or display_target(row.target)

    def _open(self, row: Node) -> bool:
        """Whether its children are on screen."""
        return row.target in (self._above_matches if self.filter else self.expanded)

    def content(self, row: Node) -> Content:
        """Indent, the directory's marker and the name; then the direction and tags
        of a drifted entry, a remove rule's mark, or a closed directory's drift."""
        marker = ("▾ " if self._open(row) else "▸ ") if row.is_dir else "  "
        parts: list[Content | str] = ["  " * row.depth, marker, row.label or row.target.name]
        if row.label and row.is_dir:
            parts += ["  ", Content.styled("its own files", "$text-muted")]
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

    # --- The detail (spec §6 Files Detail) ------------------------------------------

    def item(self, row: Node) -> FileEntry | SpecialFile | None:
        return row.entry or row.special

    def shows_contents(self, row: Node) -> bool:
        return self.rendered or row.entry is None or row.entry.row is None

    def no_body(self, row: Node) -> str | None:
        entry = row.entry
        if entry is None or entry.kind in _HAS_CONTENTS or not self.shows_contents(row):
            return None
        what = "a directory" if entry.kind == "dir" else "a removed target"
        return f"({what} has no contents)"

    def head(self, row: Node) -> Content:
        entry = row.entry
        if row.special is not None:
            return self._special_head(row.special)
        if row.label:
            text = "the files chezmoi reads its own rules, data and templates from"
            return Content(f"{display_target(row.target)}  {text}")
        if entry is None:
            return Content(f"{self.label(row)}  a directory chezmoi doesn't manage itself")
        drift = entry.row
        words = f"  {direction_words(drift)}" if drift is not None else ""
        attributes = [entry.kind, *(t for t in entry.tags if t not in ("dir", "link"))]
        source = display_target(entry.source) if entry.source is not None else "(none)"
        lines = [
            f"{self.label(row)}{words}",
            f"source      {source}",
            f"attributes  {' '.join(attributes)}",
        ]
        size = ops.target_size(entry.target)
        if size is not None:
            lines.append(f"size        {size} byte{'' if size == 1 else 's'}")
        if entry.source is not None:
            lines.append(f"commit      {self.commits.get(entry.source, READING)}")
        if drift is not None:
            overwrites = " (overwrites your change)" if drift.fix_overwrites else ""
            lines.append(f"fix         {drift.default_fix}{overwrites}")
        return self._with_reveal(lines)

    def _special_head(self, file: SpecialFile) -> Content:
        lines = [f"{display_target(file.path)}  one of chezmoi's own files"]
        size = ops.target_size(file.path)
        if size is not None:
            lines.append(f"size        {size} byte{'' if size == 1 else 's'}")
        lines.append(f"commit      {self.commits.get(file.path, READING)}")
        return self._with_reveal(lines)

    def _with_reveal(self, lines: Sequence[str]) -> Content:
        parts: list[Content | str] = ["\n".join(lines)]
        if self._revealed is not None:
            parts += ["  ", Content.styled("revealed", "$warning")]
        return Content.assemble(*parts)

    async def read_more(self, row: Node, config: ChezmoiConfig) -> None:
        source = row.entry.source if row.entry is not None else None
        if row.special is not None:
            source = row.special.path
        if source is None or source in self.commits:
            return
        try:
            found = await ops.last_commit(
                config.working_tree, source, git_runner=self.cheztui.git_runner
            )
        except GitError as e:
            # The body doesn't depend on git, so only this line says what failed.
            message = ops.mask_diagnostic(self.read_masker(), ops.failure_message(e), whole=False)
            self.cheztui.record(f"✗ {message}")
            self.commits[source] = f"✗ {message}"
            return
        if found is None:
            self.commits[source] = "(not committed)"
        else:
            commit, date = found
            self.commits[source] = f'{commit.sha[:7]} {date} "{commit.subject}"'

    def reset_detail(self) -> None:
        self.commits.clear()
        super().reset_detail()

    def _visible(self) -> tuple[Node, ...]:
        rows = self.rows or ()
        if self.filter:
            matches = [n for n in rows if self._matches(n)]
            self._above_matches = {p for n in matches for p in n.parents}
            wanted = {n.target for n in matches} | self._above_matches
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
        # The filter decides which directories are open, so nothing opens or closes under it.
        if action == "expand":  # also the key bar's, for both keys: a directory, open or not
            return row is not None and row.is_dir and not self.filter
        if action == "collapse":  # or up to the directory above, filter or not
            return row is not None and (
                bool(row.parents) or (row.is_dir and not self.filter and self._open(row))
            )
        if action == "toggle_contents":
            entry = row.entry if row is not None else None
            return entry is not None and entry.row is not None and entry.kind in _HAS_CONTENTS
        if action == "toggle_rendered":  # in sync, the contents are the rendering
            entry = row.entry if row is not None else None
            return entry is not None and entry.row is not None and "tmpl" in entry.tags
        return super().check_action(action, parameters)

    def key_label(self, key: Key) -> str:
        row = self.current()
        if key is TOGGLE:
            return "Diff" if self.rendered else "Rendered"
        if key is CONTENTS and self.rendered:
            return "Diff"
        if key is EXPAND and row is not None and row.is_dir and self._open(row):
            return "Close"
        return key.label

    def action_toggle_contents(self) -> None:
        if not self.check_action("toggle_contents", ()):
            return
        self._drop()
        self.rendered = not self.rendered
        self._render_detail()

    def action_toggle_rendered(self) -> None:
        if not self.check_action("toggle_rendered", ()):
            return
        self._drop()
        self.rendered = not self.rendered
        self._render_detail()

    def action_attributes(self) -> None:
        """`c`: read what the entries have, pick, then the preview (spec §6 *Attributes*)."""
        if self.can_write("attributes"):
            rows = [item for item in self._chosen() if isinstance(item, FileEntry)]
            self.cheztui.start_write(lambda: self.cheztui.pick_attributes(rows))

    def action_destroy(self) -> None:
        self._prepare("destroy")

    def action_ignore(self) -> None:
        """`i`: a rule in `.chezmoiignore` for each entry (spec §6 *Ignore*)."""
        if self.can_write("ignore"):
            rows = [item for item in self._chosen() if isinstance(item, FileEntry)]
            self.cheztui.start_write(lambda: self.cheztui.writes.prepare_ignore(rows))

    def _special(self) -> SpecialFile | None:
        row = self.current()
        return row.special if row is not None else None

    def can_write(self, action: str) -> bool:
        special = self._special()
        if action == "edit" and special is not None:
            return self.cheztui.writing is None and ops.special_eligibility(special) is None
        return super().can_write(action)

    def action_edit(self) -> None:
        """`e`, on a special file too: cheztui edits those itself (DEC-43)."""
        special = self._special()
        if special is None:
            super().action_edit()
        elif self.can_write("edit"):
            self.cheztui.start_write(lambda: self.cheztui.writes.prepare_special(special))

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
