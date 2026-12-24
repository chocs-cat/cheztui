"""The attribute picker (spec §6 Files *Attributes*; DEC-49).

One line per attribute every chosen entry can have, starting from what chezmoi
says each is: set, unset, or mixed where only some have it. `space` changes the
current line, `enter` dismisses with what was changed, and does nothing while
nothing was; `esc` dismisses with None. It runs nothing itself.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Static

from cheztui.ops import EXCLUSIVE, Attribute, Attributes, display_target, targets_text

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
MARKS: dict[bool | None, str] = {True: "[x]", False: "[ ]", None: "[~]"}
NOTHING_SHARED = "The selected entries have no attribute in common."
NOTHING_CHANGED = "nothing changed"
MIXED = "only some have it"

Changes = dict[Attribute, bool]


class AttributePicker(ModalScreen[Changes | None]):
    DEFAULT_CSS = """
    AttributePicker { align: center middle; }
    AttributePicker > Vertical {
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

    def __init__(self, found: Attributes) -> None:
        super().__init__()
        self.found = found
        self.start = dict(found.state)
        self.now = dict(found.state)
        self.names = tuple(self.start)
        self.current = 0

    @property
    def changes(self) -> Changes:
        """What differs from the start; a line left mixed is no change."""
        return {
            name: value
            for name, value in self.now.items()
            if value is not None and value != self.start[name]
        }

    def compose(self) -> ComposeResult:
        with Vertical() as box:
            box.border_title = f"Attributes of {targets_text(self.found.taken)}"
            with VerticalScroll(id="picker-body"):
                if not self.names:
                    yield Static(NOTHING_SHARED, markup=False)
                for name in self.names:
                    yield Static(id=f"attribute-{name}", markup=False, classes="attribute")
                left_out = [e for e in self.found.plan.entries if e.excluded is not None]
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
            words = MIXED if self.now[name] is None else WORDS[name]
            parts: list[Content | str] = [f"{MARKS[self.now[name]]} {name.ljust(10)}  {words}"]
            if name in self.changes:
                parts += ["  ", Content.styled("changed", "$warning")]
            line.update(Content.assemble(*parts))
            line.set_class(i == self.current, "-current")
        keys = [("enter", "Preview")] if self.changes else []
        keys += [("space", "Change"), ("j/k", "Move")] if self.names else []
        footer: list[Content | str] = [] if self.changes else [NOTHING_CHANGED]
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
        """Set, then unset; one that started mixed then goes back to mixed."""
        if not self.names:
            return
        name = self.names[self.current]
        steps = (None, True, False) if self.start[name] is None else (False, True)
        value = self.now[name] = steps[(steps.index(self.now[name]) + 1) % len(steps)]
        for pair in EXCLUSIVE:
            if name in pair:
                other = pair[1] if name == pair[0] else pair[0]
                # Only one of the two holds; the other comes back with its start.
                self.now[other] = False if value else self.start[other]
        self._render_lines()

    def action_done(self) -> None:
        if self.changes:
            self.dismiss(self.changes)

    def action_cancel(self) -> None:
        self.dismiss(None)
