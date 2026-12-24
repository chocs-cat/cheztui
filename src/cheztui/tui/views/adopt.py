"""The Adopt view: what chezmoi doesn't manage yet, to add, ignore or delete on
every machine, and under it the ignore rules in effect, to take back
(spec §6 Adopt; DEC-45, DEC-46, DEC-48, DEC-52).

chezmoi lists a wholly unmanaged directory as one entry; its children are read
when it is first opened, and again with each refresh. The directories that only
lead to an entry start open. What is listed comes from `ops.read_adopt`, which
the app runs; a directory opened meanwhile is read here, for the listing on
screen, and dropped when a new one replaces it.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from textual.content import Content

from cheztui import ops
from cheztui.chezmoi import ChezmoiError, ChezmoiFailed
from cheztui.ops import IgnoreFile, IgnoreRule, Unmanaged, UnmanagedEntry, display_target
from cheztui.special import SpecialFile
from cheztui.tui import keys
from cheztui.tui.keys import Key
from cheztui.tui.views.entry import READING
from cheztui.tui.views.tree import EXPAND, TreeNode, TreeView

ADD = Key(
    "a",
    "Add to chezmoi, choosing flags (template, encrypt, create, exact, follow)",
    (("a", "add"),),
    label="Add",
    palette=True,
)
IGNORE = Key(
    "i",
    "Ignore: chezmoi leaves it alone from now on; nothing is deleted",
    (("i", "ignore"),),
    label="Ignore",
    palette=True,
)

UNIGNORE = Key(
    "u",
    "Un-ignore: take the ignore rule out of its file",
    (("u", "unignore"),),
    label="Un-ignore",
    palette=True,
)
REMOVE = Key(
    "X",
    "Delete on every machine, each on its next apply (a rule in .chezmoiremove)",
    (("X", "remove"),),
    palette=True,
)

NOTHING_ADDED = "nothing added"  # the picker was left

ACTIONS: dict[str, ops.Action] = {"add": "add", "ignore": "ignore", "remove": "remove"}

NO_BODY: dict[ops.UnmanagedKind, str] = {
    "dir": "(a directory: → lists what is in it)",
    "symlink": "(a symlink has no contents of its own)",
    "other": "(a pipe, a socket or a device: chezmoi can't add it)",
}


@dataclass(frozen=True)
class AdoptNode(TreeNode):
    """An unmanaged entry, or a directory above one, which has no `entry`; or in the
    second section its heading, a rule, or a rules file that failed."""

    entry: UnmanagedEntry | None = None
    rule: IgnoreRule | None = None
    broken: SpecialFile | None = None  # its `label` says why


# The second section's heading; no target is a relative path.
RULES = AdoptNode(Path("ignore rules"), 0, (), is_dir=True)


def rule_nodes(files: Sequence[IgnoreFile], errors: Mapping[Path, str]) -> tuple[AdoptNode, ...]:
    """The rules under their heading, or nothing in a source with no ignore file."""
    if not files:
        return ()
    nodes = [RULES]
    for found in files:
        file, above = found.file, (RULES.target,)
        if file.path in errors:
            nodes.append(AdoptNode(file.path, 1, above, False, broken=file))
        nodes += [AdoptNode(r.key, 1, above, False, rule=r) for r in found.rules]
    return tuple(nodes)


def tree(found: Unmanaged) -> tuple[AdoptNode, ...]:
    """The entries and the children read so far, depth first, under the directories
    above them, each directory's children by name in code-point order."""
    entries = {e.target: e for group in (found.entries, *found.children.values()) for e in group}
    paths: dict[tuple[str, ...], Path] = {}
    for target in entries:
        parts = target.relative_to(found.dest_dir).parts
        for depth in range(len(parts)):
            paths[parts[: depth + 1]] = found.dest_dir.joinpath(*parts[: depth + 1])
    nodes = []
    for parts, path in sorted(paths.items()):
        entry = entries.get(path)
        nodes.append(
            AdoptNode(
                target=path,
                depth=len(parts) - 1,
                parents=tuple(paths[parts[:n]] for n in range(1, len(parts))),
                is_dir=entry is None or entry.kind == "dir",
                entry=entry,
            )
        )
    return tuple(nodes)


class AdoptView(TreeView[AdoptNode]):
    NAME = "Adopt"
    NUMBER = 6
    EMPTY = "nothing unmanaged under adopt.roots"
    KEYS = (ADD, IGNORE, UNIGNORE, EXPAND, REMOVE)
    BINDINGS = keys.bindings(KEYS)

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.stale = True  # not read since the last refresh, or ever
        self.closed: set[Path] = set()  # the directories leading to entries, closed by hand
        self.found: Unmanaged | None = None
        self.broken: dict[Path, str] = {}  # directories whose children can't be read
        self._entries: frozenset[Path] = frozenset()
        self._rules: tuple[AdoptNode, ...] = ()  # the second section
        self._rule_errors: dict[Path, str] = {}  # rules files that failed
        self._unlisted: str | None = None  # why nothing unmanaged is listed

    @property
    def count(self) -> int | None:
        return None  # nothing here needs attention (spec §4)

    # --- Rows --------------------------------------------------------------------------

    @property
    def opened_dirs(self) -> set[Path]:
        """The directories whose children a refresh reads again: a closed one's too,
        so that what is selected in it stays listed."""
        return self.expanded | set(self.found.children if self.found is not None else ())

    def show_found(
        self,
        found: Unmanaged | ChezmoiError,
        rules: Sequence[IgnoreFile] | ChezmoiError,
    ) -> None:
        """A refresh's two sections; one that failed leaves the other."""
        # A read of children still under way was for the listing this one replaces.
        self.workers.cancel_group(self, "children")
        if isinstance(rules, ChezmoiError):
            # Both can fail for one reason, which is then said once.
            same = isinstance(found, ChezmoiError) and str(found) == str(rules)
            error = "" if same else self.failure(rules)
            self._rule_errors = {RULES.target: error} if error else {}
            self._rules = (RULES,) if error else ()
        else:
            failed = {f.file.path: f.error for f in rules if f.error is not None}
            self._rule_errors = {path: self.failure(e) for path, e in failed.items()}
            self._rules = rule_nodes(rules, self._rule_errors)
        if isinstance(found, ChezmoiError):
            self.found, self.broken, self._entries = None, {}, frozenset()
            self._unlisted = f"✗ {self.failure(found)}"
            if self._rules:
                self.show_rows(self._rules, self._unlisted)
            else:
                self.show_message(self._unlisted)
            return
        self.broken = {d: self.failure(e) for d, e in found.failed.items()}
        self._show(found)
        # Opened since that refresh started, so not in it.
        for entry in self._waiting():
            self._read_children(entry.target)

    def _show(self, found: Unmanaged) -> None:
        self.found = found
        rows = tree(found)
        self._entries = frozenset(n.target for n in rows if n.entry is not None)
        # With nothing unmanaged, the rules alone would leave that unsaid.
        self.show_rows((*rows, *self._rules), self.EMPTY if self._rules and not rows else None)

    def show_message(self, message: str | None) -> None:
        self.workers.cancel_group(self, "children")
        self.found = None
        super().show_message(message)

    def _unread(self, target: Path) -> bool:
        assert self.found is not None
        return target not in self.found.children and target not in self.broken

    def _waiting(self) -> list[UnmanagedEntry]:
        return [
            n.entry
            for n in self.rows or ()
            if n.entry is not None
            and n.is_dir
            and n.target in self.expanded
            and self._unread(n.target)
        ]

    def _read_children(self, directory: Path) -> None:
        self.run_worker(self._children(directory), group="children")

    async def _children(self, directory: Path) -> None:
        masker = self.read_masker()
        read = ops.unmanaged_children(self.cheztui.chezmoi, directory)
        listing = self.found
        try:
            children = await ops.sanitized(read, masker, whole=False)
        except ChezmoiError as e:
            children = None
            message = self.failure(e)
        # Cancelled with its listing (`show_found`), unless it had already ended.
        if self.found is None or listing is None or self.cheztui.closing:
            return
        if directory not in self._entries:
            return
        if children is None:
            self.broken[directory] = message
            self._show(self.found)
        else:
            self._show(replace(self.found, children={**self.found.children, directory: children}))

    def failure(self, error: ChezmoiError) -> str:
        """Log a failed read, masked, and word it (DEC-33)."""
        message = ops.mask_diagnostic(self.read_masker(), ops.failure_message(error), whole=False)
        # A directory's failure inside a listing comes as it was raised.
        stderr = error.stderr if isinstance(error, ChezmoiFailed) else ""
        stderr = ops.mask_diagnostic(self.read_masker(), stderr, whole=False)
        self.cheztui.record(f"✗ {message}", stderr.rstrip("\n") or message)
        return message

    def is_entry(self, row: AdoptNode) -> bool:
        return row.entry is not None or row.rule is not None

    def label(self, row: AdoptNode) -> str:
        if row.rule is not None:
            return f"{row.rule.shown}  {row.rule.file.relative}"
        if row.broken is not None:
            return row.broken.relative
        return str(row.target) if row is RULES else super().label(row)

    def opened(self, target: Path) -> bool:
        return target in self.expanded if target in self._entries else target not in self.closed

    def set_open(self, row: AdoptNode, on: bool) -> None:
        if row.entry is None:
            (self.closed.discard if on else self.closed.add)(row.target)
            return
        super().set_open(row, on)
        if on and self.found is not None:
            self.broken.pop(row.target, None)  # opening it again tries again
            if self._unread(row.target):
                self._read_children(row.target)

    def content(self, row: AdoptNode) -> Content:
        marker = ("▾ " if self._open(row) else "▸ ") if row.is_dir else "  "
        name = row.target.name
        if row.rule is not None:
            name = row.rule.shown
        elif row.broken is not None:
            name = row.broken.relative
        parts: list[Content | str] = ["  " * row.depth, marker, name]
        note = self._note(row)
        if note:
            parts += ["  ", Content.styled(note, "$text-muted")]
        return Content.assemble(*parts)

    def _note(self, row: AdoptNode) -> str:
        if row.rule is not None:
            return row.rule.file.relative
        if row.target in self._rule_errors:
            return f"✗ {self._rule_errors[row.target]}"
        entry = row.entry
        if entry is None:
            return ""
        if entry.kind != "dir":
            return {"symlink": "link", "other": "can't be added"}.get(entry.kind, "")
        if not self._open(row) or self.found is None:
            return ""
        if row.target in self.broken:
            return f"✗ {self.broken[row.target]}"
        children = self.found.children.get(row.target)
        if children is None:
            return READING
        return "" if children else "nothing to add in it"

    # --- The detail (spec §6 Adopt *Detail*) ------------------------------------------

    def item(self, row: AdoptNode) -> UnmanagedEntry | IgnoreRule | SpecialFile | None:
        return row.entry or row.rule or row.broken

    def shows_contents(self, row: AdoptNode) -> bool:
        return True

    def no_body(self, row: AdoptNode) -> str | None:
        return NO_BODY.get(row.entry.kind) if row.entry is not None else None

    def head(self, row: AdoptNode) -> Content:
        if row is RULES:
            return Content("the rules chezmoi ignores files by, as they are on this machine")
        if row.rule is not None:
            lines = [f"{row.rule.shown}  an ignore rule"]
            lines.append(f"file  {display_target(row.rule.file.path)}")
            return self._with_reveal(lines)
        if row.broken is not None:
            why = self._rule_errors.get(row.target, "")
            return self._with_reveal([f"{display_target(row.broken.path)}  no rules read", why])
        if row.entry is None:
            return Content(f"{self.label(row)}  a directory holding what isn't managed")
        lines = [f"{self.label(row)}  not managed", f"kind  {row.entry.kind}"]
        try:
            found = os.lstat(row.target)
            if row.entry.kind == "symlink":
                lines.append(f"to    {row.target.readlink()}")
        except OSError as e:
            lines.append(f"✗ {e.strerror}")
        else:
            if stat.S_ISREG(found.st_mode):
                lines.append(f"size  {found.st_size} byte{'' if found.st_size == 1 else 's'}")
            lines.append(f"mode  {stat.filemode(found.st_mode)}")
        return self._with_reveal(lines)

    def _with_reveal(self, lines: Sequence[str]) -> Content:
        parts: list[Content | str] = ["\n".join(lines)]
        if self._revealed is not None:
            parts += ["  ", Content.styled("revealed", "$warning")]
        return Content.assemble(*parts)

    # --- The actions (spec §6 Adopt *Keys*) --------------------------------------------

    def _unmanaged(self) -> list[UnmanagedEntry]:
        return [n.entry for n in self.targets() if n.entry is not None]

    def _chosen_rules(self) -> list[IgnoreRule]:
        return [n.rule for n in self.targets() if n.rule is not None]

    def can_write(self, action: str) -> bool:
        """Each key takes its own section's rows, and no other's."""
        if action == "unignore":
            return self.cheztui.writing is None and bool(self._chosen_rules())
        return self.cheztui.writing is None and any(
            ops.eligibility(ACTIONS[action], entry) is None for entry in self._unmanaged()
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ACTIONS or action == "unignore":
            return self.can_write(action)
        return super().check_action(action, parameters)

    def action_add(self) -> None:
        """`a`: pick the flags, then the preview (spec §6 *Add*)."""
        if self.can_write("add"):
            rows = self._unmanaged()
            self.cheztui.start_write(lambda: self.cheztui.pick_add(rows), left=NOTHING_ADDED)

    def action_ignore(self) -> None:
        """`i`: a rule in `.chezmoiignore` for each entry (spec §6 *Ignore*)."""
        if self.can_write("ignore"):
            rows = self._unmanaged()
            self.cheztui.start_write(lambda: self.cheztui.writes.prepare_ignore_unmanaged(rows))

    def action_unignore(self) -> None:
        """`u`: take the rules out of their files (spec §6 *Un-ignore*)."""
        if self.can_write("unignore"):
            rules = self._chosen_rules()
            self.cheztui.start_write(lambda: self.cheztui.writes.prepare_unignore(rules))

    def action_remove(self) -> None:
        """`X`: a rule in `.chezmoiremove` for each entry (spec §6 *Delete on every
        machine*; DEC-46)."""
        if self.can_write("remove"):
            rows = self._unmanaged()
            self.cheztui.start_write(lambda: self.cheztui.writes.prepare_remove(rows))
