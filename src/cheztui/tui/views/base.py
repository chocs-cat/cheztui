"""The list and detail panes every view fills (spec §4; DEC-2, DEC-33)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, Generic, TypeVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.widgets import Input, OptionList, Rule, Static
from textual.widgets.option_list import Option

from cheztui.tui.keys import Key

Row = TypeVar("Row")

SELECTED = "●"


class RowList(OptionList, inherit_bindings=False):
    """The list pane. Its keys are the app's (spec §5 Keys), so it has none of its own."""


class Detail(VerticalScroll, inherit_bindings=False):
    """The detail pane; it scrolls on the app's keys, and takes focus only when stacked."""

    can_focus = False


class FilterInput(Input):
    """The one-line filter under the list (spec §4 List)."""

    BINDINGS = [Binding("escape", "clear", show=False)]

    def action_clear(self) -> None:
        self.value = ""
        self.post_message(self.Submitted(self, self.value))


class ListDetail(Container, Generic[Row]):
    """A list of rows keyed by target, and the current row's detail.

    The rows are `None` before the view's read succeeds (blank), or a
    sequence, empty when there's nothing to list; `message` replaces them
    with a line such as a read's error. The filter and the selection
    belong to the list: the selection is a set of targets (spec §4 List).
    The detail is a head, a rule and a body.
    """

    class Changed(Message):
        """The current row or its detail changed: the key bar may need redrawing."""

    NAME: ClassVar[str] = ""
    NUMBER: ClassVar[int] = 0  # its key, and its place among the tabs (spec §4)
    KEYS: ClassVar[tuple[Key, ...]] = ()
    EMPTY: ClassVar[str] = ""  # the one line shown with no rows

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.rows: tuple[Row, ...] | None = None
        self.message: str | None = None
        self.filter = ""
        self.selected: set[Path] = set()
        self.shown: tuple[Row, ...] = ()  # the rows the filter shows, in list order

    # What a view says about its rows.

    def key(self, row: Row) -> Path:
        raise NotImplementedError

    def label(self, row: Row) -> str:
        """The row's target as shown: what the filter matches (spec §4 List)."""
        raise NotImplementedError

    def content(self, row: Row) -> Content:
        """The row's list line after the gutter; by default its label."""
        return Content(self.label(row))

    def head(self, row: Row) -> Content | str:
        return ""

    def body(self, row: Row) -> Content | str:
        return ""

    def key_label(self, key: Key) -> str:
        """The key bar's word for one of the view's keys, which may follow its state."""
        return key.label

    def reset_detail(self) -> None:
        """A refresh started: drop whatever the detail keeps until the next one."""

    @property
    def can_reveal(self) -> bool:
        """Whether `R` works on the detail now (spec §5 Keys)."""
        return False

    def toggle_reveal(self) -> None:
        """`R`: reveal the detail's masked values, or mask them again."""

    def entered(self) -> None:
        """The view came on screen: put its cursor in sight."""
        self.call_after_refresh(self.query_one(RowList).scroll_to_highlight)
        self._render_detail()

    def left(self) -> None:
        """The view went off screen."""

    # The panes.

    def compose(self) -> ComposeResult:
        with Container(id="panes"):
            with Vertical(id="list-pane"):
                yield RowList(id="list")
                yield Static(id="list-message", markup=False)
                yield FilterInput(id="filter", placeholder="filter", compact=True)
            with Detail(id="detail"):
                yield Static(id="detail-head", markup=False)
                yield Rule(id="detail-rule")
                yield Static(id="detail-body", markup=False)

    @property
    def count(self) -> int | None:
        """The rows to show on the view's tab, or None for no count (spec §4 Tab label)."""
        return len(self.rows) if self.rows else None

    @property
    def has_rows(self) -> bool:
        return bool(self.rows)

    def show_rows(self, rows: Sequence[Row], message: str | None = None) -> None:
        """New rows from a refresh: the selection keeps the targets still listed (spec §4).

        `message` goes under them, for a read that failed in part.
        """
        self.rows, self.message = tuple(rows), message
        self.selected &= {self.key(r) for r in self.rows}
        self._render_rows()

    def show_message(self, message: str | None) -> None:
        """Replace the rows with `message`, or with nothing at all when it's None."""
        self.rows, self.message = None, message
        self.selected.clear()
        self._render_rows()

    def current(self) -> Row | None:
        index = self.query_one(RowList).highlighted
        return self.shown[index] if index is not None and index < len(self.shown) else None

    def targets(self) -> list[Row]:
        """What an action takes: the selected rows the filter shows, in list order, else
        the current row (spec §4 List, DEC-33)."""
        chosen = [r for r in self.shown if self.key(r) in self.selected]
        if chosen:
            return chosen
        row = self.current()
        return [row] if row is not None else []

    def _matches(self, row: Row) -> bool:
        return self.filter.casefold() in self.label(row).casefold()

    def _visible(self) -> tuple[Row, ...]:
        """The rows on screen: by default those the filter matches."""
        return tuple(r for r in self.rows or () if self._matches(r))

    def _near(self, row: Row) -> tuple[Path, ...]:
        """Where the cursor goes, first one shown, when the rows are rebuilt around `row`."""
        return (self.key(row),)

    def _render_rows(self) -> None:
        """Rebuild the list; the current row stays on its target, else at its position."""
        listing = self.query_one(RowList)
        current = self.current()
        position = listing.highlighted or 0
        near = self._near(current) if current is not None else ()
        self.shown = self._visible()
        listing.clear_options()
        listing.add_options(Option(self._prompt(r), id=str(self.key(r))) for r in self.shown)
        if self.shown:
            keys = [self.key(r) for r in self.shown]
            position = next((keys.index(k) for k in near if k in keys), position)
            listing.highlighted = min(position, len(self.shown) - 1)
        empty = self.EMPTY if self.rows == () else ""
        self.query_one("#list-message", Static).update(self.message or empty)
        self.set_class(not self.rows, "-no-rows")
        self.set_class(bool(self.rows and self.message), "-partial")
        self._render_detail()

    def _prompt(self, row: Row) -> Content:
        gutter = SELECTED if self.key(row) in self.selected else " "
        return Content.assemble(gutter, " ", self.content(row))

    def _render_detail(self) -> None:
        row = self.current()
        if row is None:
            self.show_detail(None, "")
        else:
            self.show_detail(self.head(row), self.body(row))

    def show_detail(self, head: Content | str | None, body: Content | str) -> None:
        """Fill the detail pane; with no head, there's no rule either."""
        self.query_one("#detail-head", Static).update(head or "")
        self.query_one("#detail-head").display = head is not None
        self.query_one("#detail-rule").display = head is not None
        self.query_one("#detail-body", Static).update(body)
        self.post_message(self.Changed())

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._render_detail()

    # The list's keys, run by the app (spec §5 Keys).

    def move(self, step: int) -> None:
        """Move the current row by `step`, stopping at either end."""
        listing = self.query_one(RowList)
        if listing.option_count and listing.highlighted is not None:
            target = listing.highlighted + step
            listing.highlighted = max(0, min(target, listing.option_count - 1))

    def clear_selection(self) -> None:
        self.selected.clear()
        if self.rows is not None:
            self._render_rows()

    def toggle_selected(self) -> None:
        row = self.current()
        if row is None:
            return
        self.selected ^= {self.key(row)}
        index = self.query_one(RowList).highlighted
        assert index is not None
        self.query_one(RowList).replace_option_prompt_at_index(index, self._prompt(row))

    def open_filter(self) -> None:
        field = self.query_one(FilterInput)
        field.display = True
        field.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self.filter = event.value
        self._render_rows()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """`enter` keeps the filter, `esc` clears it; either returns to the list."""
        event.stop()
        self.filter = event.value
        event.input.display = bool(self.filter)
        self._render_rows()
        self.query_one(RowList).focus()
