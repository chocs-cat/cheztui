"""The attribute picker (spec §6 Files *Attributes*; DEC-49), and Adopt's flag
picker (§6 Adopt *Add's flags*; DEC-52).

For attributes, one line per attribute every chosen entry can have, starting from what chezmoi
says each is: set, unset, or mixed where only some have it. `space` changes the
current line, `enter` dismisses with what was changed, and does nothing while
nothing was. Flags start unset, and `enter` goes on with none set too. `esc`
dismisses with None. Neither runs anything itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Generic, TypeVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Static

from cheztui.ops import (
    EXCLUSIVE,
    FILE_FLAGS,
    AddChoice,
    AddFlag,
    Attribute,
    Attributes,
    WritePlan,
    display_target,
    targets_text,
)

WORDS: dict[Attribute, str] = {
    "private": "only you can read it",
    "readonly": "nobody can write to it",
    "executable": "it can be run",
    "empty": "kept even when it is empty",
    "template": "rendered when it is applied",
    "encrypted": "encrypted in the source",
    "create": "written only where it doesn't exist yet",
    "exact": "applying deletes what chezmoi doesn't manage in it",
    "once": "runs once for each version of its contents",
    "onchange": "runs when its contents change",
    "before": "runs before the files are written",
    "after": "runs after the files are written",
}
FLAG_WORDS: dict[AddFlag, str] = {
    "template": "added as a template, rendered when it is applied",
    "encrypt": "encrypted in the source",
    "create": "written only where it doesn't exist yet",
    "exact": "applying deletes what chezmoi doesn't manage in it",
    "follow": "adds the file the symlink points at, not the symlink",
}
MARKS: dict[bool | None, str] = {True: "[x]", False: "[ ]", None: "[~]"}
NOTHING_SHARED = "The selected entries have no attribute in common."
NOTHING_CHANGED = "nothing changed"
MIXED = "only some have it"

Changes = dict[Attribute, bool]


Picked = TypeVar("Picked")


class Picker(ModalScreen[Picked | None], Generic[Picked]):
    """Lines to set and unset with `space`."""

    DEFAULT_CSS = """
    Picker { align: center middle; }
    Picker > Vertical {
        width: 80;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        border: round $primary;
        background: $background;
        padding: 0 1;
    }
    #picker-body { height: auto; }
    #picker-left-out { margin-top: 1; color: $text-muted; }
    .attribute.-current {
        color: $block-cursor-foreground;
        background: $block-cursor-background;
        text-style: $block-cursor-text-style;
    }
    #picker-footer { height: 1; margin-top: 1; }
    """

    BINDINGS = [
        Binding("enter", "done", show=False),
        Binding("escape", "cancel", show=False),
        Binding("space", "change", show=False),
        Binding("j,down", "move(1)", show=False),
        Binding("k,up", "move(-1)", show=False),
    ]

    def __init__(self, title: str, names: Sequence[str], plan: WritePlan) -> None:
        super().__init__()
        self.heading = title
        self.names = tuple(names)
        self.plan = plan
        self.current = 0

    def line(self, name: str) -> list[Content | str]:
        raise NotImplementedError

    def change(self, name: str) -> None:
        raise NotImplementedError

    @property
    def result(self) -> Picked | None:
        """What `enter` dismisses with, or None while it has nothing to do."""
        raise NotImplementedError

    def compose(self) -> ComposeResult:
        with Vertical() as box:
            box.border_title = self.heading
            with VerticalScroll(id="picker-body"):
                if not self.names:
                    yield Static(NOTHING_SHARED, markup=False)
                for name in self.names:
                    yield Static(id=f"attribute-{name}", markup=False, classes="attribute")
                left_out = [e for e in self.plan.entries if e.excluded is not None]
                if left_out:
                    lines = [
                        f"left out: {display_target(e.target)} ({e.excluded})" for e in left_out
                    ]
                    yield Static("\n".join(lines), markup=False, id="picker-left-out")
            yield Static(id="picker-footer", markup=False)

    def on_mount(self) -> None:
        self._render_lines()

    def _render_lines(self) -> None:
        for i, name in enumerate(self.names):
            line = self.query_one(f"#attribute-{name}", Static)
            line.update(Content.assemble(*self.line(name)))
            line.set_class(i == self.current, "-current")
        ready = self.result is not None
        keys = [("enter", "Preview")] if ready else []
        keys += [("space", "Change"), ("j/k", "Move")] if self.names else []
        footer: list[Content | str] = [] if ready else [NOTHING_CHANGED]
        for key, label in [*keys, ("esc", "Cancel")]:
            if footer:
                footer.append("  ")
            footer += [Content.styled(key, "bold $accent"), f" {label}"]
        self.query_one("#picker-footer", Static).update(Content.assemble(*footer))

    def action_move(self, step: int) -> None:
        if self.names:
            self.current = max(0, min(self.current + step, len(self.names) - 1))
            self._render_lines()
            self.query_one(f"#attribute-{self.names[self.current]}").scroll_visible(animate=False)

    def action_change(self) -> None:
        if self.names:
            self.change(self.names[self.current])
            self._render_lines()

    def action_done(self) -> None:
        result = self.result
        if result is not None:
            self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)


class AttributePicker(Picker[Changes]):
    def __init__(self, found: Attributes) -> None:
        self.start: dict[str, bool | None] = {str(k): v for k, v in found.state}
        super().__init__(f"Attributes of {targets_text(found.taken)}", [*self.start], found.plan)
        self.found = found
        self.now = dict(self.start)

    @property
    def changes(self) -> Changes:
        """What differs from the start; a line left mixed is no change."""
        return {
            name: value
            for name in WORDS
            if name in self.now
            and (value := self.now[name]) is not None
            and value != self.start[name]
        }

    @property
    def result(self) -> Changes | None:
        return self.changes or None

    def line(self, name: str) -> list[Content | str]:
        value = self.now[name]
        words = MIXED if value is None else {str(k): v for k, v in WORDS.items()}[name]
        parts: list[Content | str] = [f"{MARKS[value]} {name.ljust(10)}  {words}"]
        if name in self.changes:
            parts += ["  ", Content.styled("changed", "$warning")]
        return parts

    def change(self, name: str) -> None:
        """Set, then unset; one that started mixed then goes back to mixed."""
        steps = (None, True, False) if self.start[name] is None else (False, True)
        value = self.now[name] = steps[(steps.index(self.now[name]) + 1) % len(steps)]
        for pair in EXCLUSIVE:
            if name in pair:
                other = pair[1] if name == pair[0] else pair[0]
                # Only one of the two holds; the other comes back with its start.
                self.now[other] = False if value else self.start[other]


class FlagPicker(Picker[frozenset[AddFlag]]):
    def __init__(self, found: AddChoice) -> None:
        super().__init__(f"Add {targets_text(found.taken)}", found.offered, found.plan)
        self.found = found
        self.flags: set[AddFlag] = set()

    @property
    def result(self) -> frozenset[AddFlag]:
        return frozenset(self.flags)

    def line(self, name: str) -> list[Content | str]:
        words = {str(k): v for k, v in FLAG_WORDS.items()}[name]
        return [f"{MARKS[name in self.flags]} {name.ljust(8)}  {words}"]

    def change(self, name: str) -> None:
        self.flags ^= {flag for flag in self.found.offered if flag == name}
        if not self.found.needs_follow:
            return
        # A symlink takes a file's flags only along with `follow` (spec §6 Adopt).
        if name == "follow" and "follow" not in self.flags:
            self.flags -= FILE_FLAGS
        elif self.flags & FILE_FLAGS:
            self.flags.add("follow")
