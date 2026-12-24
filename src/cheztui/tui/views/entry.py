"""What a view of chezmoi entries shares: the detail's body and its reads
(spec §6 *Rows and detail in the TUI*, §6 Files *Detail*; DEC-34, DEC-42).

A body is chezmoi's diff, or the target state's contents (a template's
rendered output), read in one exclusive worker and kept per row until the
next refresh (DEC-6), each for the row value it was read with: a row whose
tags or source changed is read again, so a body is always masked for the row
on screen (DEC-34); `R` re-reads the one on screen unmasked, and the clear
text lives only in the pane (DEC-17, DEC-30). Nothing is read for a view that
is off screen. Reading, masking and cutting are `ops.drift_body`'s.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar, cast

from textual.content import Content

from cheztui import ops
from cheztui.chezmoi import ChezmoiConfig, ChezmoiError, ChezmoiFailed
from cheztui.ops import DriftBody, DriftRow, FileEntry, IgnoreRule, UnmanagedEntry
from cheztui.secrets import Masker
from cheztui.special import SpecialFile
from cheztui.tui.keys import Key
from cheztui.tui.views.base import ListDetail, RowList
from cheztui.tui.widgets.diff import diff_content

if TYPE_CHECKING:
    from cheztui.tui.app import CheztuiApp

READING = "reading…"
NO_DIFF = "(no diff)"
EMPTY_CONTENTS = "(empty)"

Row = TypeVar("Row")

# Drift's actions, which both views take (spec §6 Drift *Keys*, §6 Files; DEC-42).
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

# What each write key prepares, over the targets or the current row (spec §6 *Prepare*).
TARGETS: dict[str, ops.Action] = {
    "apply": "apply",
    "re_add": "re-add",
    "forget": "forget",
    "attributes": "chattr",  # Files only, as are destroy and ignore
    "destroy": "destroy",
    "ignore": "ignore",
    "merge_selection": "merge",
}
CURRENT: dict[str, ops.Action] = {"edit": "edit", "merge": "merge", "edit_source": "edit-source"}
WRITES = frozenset({*TARGETS, *CURRENT, "fix"})

# What a row's body is read for.
Item = DriftRow | FileEntry | SpecialFile | UnmanagedEntry | IgnoreRule

# The pane's body: a target, its contents (not the diff), revealed.
BodyKey = tuple[Path, bool, bool]


class EntryView(ListDetail[Row], Generic[Row]):
    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        # Masked only, until a refresh; each with the row value it was read for.
        self.bodies: dict[tuple[Path, bool], tuple[object, DriftBody]] = {}
        self.rendered = False  # the contents are on screen in the diff's place
        self.revealing = False  # `R`: the body on screen is read unmasked
        self._revealed: str | None = None  # that clear text, in the pane alone
        self._failed: tuple[BodyKey, str] | None = None  # a failed read's pane line
        self._reading: BodyKey | None = None  # the read in flight
        self._read_id = 0
        self._row: object = None  # the row value the detail shows
        self._config: asyncio.Future[ChezmoiConfig] | None = None  # this refresh's

    @property
    def cheztui(self) -> CheztuiApp:
        return cast("CheztuiApp", self.app)

    # --- What a view says about a row's body ---------------------------------------

    def item(self, row: Row) -> Item | None:
        """What the row's body is read for, or None when there is nothing to read."""
        raise NotImplementedError

    def shows_contents(self, row: Row) -> bool:
        """Whether the body is the contents rather than the diff."""
        return self.rendered

    def no_body(self, row: Row) -> str | None:
        """The line shown in place of a body that doesn't exist."""
        return None

    async def read_body(
        self,
        item: Item,
        dest_dir: Path,
        *,
        contents: bool,
        reveal: bool,
    ) -> DriftBody:
        """The body, masked unless `reveal`; errors propagate unmasked."""
        settings = self.cheztui.settings
        if isinstance(item, IgnoreRule):
            item = item.file  # what it was read from
        if isinstance(item, SpecialFile):
            return ops.special_body(settings.secrets, item, dest_dir, reveal=reveal)
        if isinstance(item, UnmanagedEntry):
            return await ops.unmanaged_body(settings.secrets, item, dest_dir, reveal=reveal)
        return await ops.drift_body(
            self.cheztui.chezmoi,
            settings.secrets,
            item,
            dest_dir,
            context=settings.ui.diff_context,
            rendered=contents,
            reveal=reveal,
        )

    async def read_more(self, row: Row, config: ChezmoiConfig) -> None:
        """Whatever else the head shows, read along with the body."""

    # --- The body and its reads (spec §6 Detail reads) ------------------------------

    def _pane(self, row: Row) -> BodyKey:
        return (self.key(row), self.shows_contents(row), self.revealing)

    def _render_detail(self) -> None:
        if not self.query(RowList):
            return  # quitting: a body read that ended as the app closed
        row = self.current()
        item = self.item(row) if row is not None else None
        if item != self._row:
            # Another row, none, or a refresh's new value for this one: the diff again,
            # masked (spec §6 Body: rendered, Reveal), and nothing read for the old value.
            self._drop()
            self.rendered = False
        self._row = item
        if row is None:
            self.show_detail(None, "")
            return
        # Start the read before drawing: a worker can finish before `run_worker`
        # returns (eager tasks), and the pane must show its result, not `reading…`.
        if item is not None and self.display:
            self._ensure_read(row)
        self.show_detail(self.head(row), self._body(row) if item is not None else "")

    def _shown_text(self, row: Row) -> str | None:
        return self._revealed if self.revealing else self._cached(row)

    def _ensure_read(self, row: Row) -> None:
        pane = self._pane(row)
        failed = self._failed is not None and self._failed[0] == pane
        if not failed and self._shown_text(row) is None and self._reading != pane:
            self._start(row)

    def _body(self, row: Row) -> Content | str:
        """What the body shows now."""
        pane = self._pane(row)
        if self._failed is not None and self._failed[0] == pane:
            return Content.styled(f"✗ {self._failed[1]}", "$error")
        text = self._shown_text(row)
        if text is None:
            return READING
        if self.no_body(row) is not None:
            return Content.styled(text, "$text-muted")
        if not self.shows_contents(row):
            return diff_content(text) if text else NO_DIFF
        return Content(text.removesuffix("\n")) if text else EMPTY_CONTENTS

    def _cached_body(self, row: Row) -> DriftBody | None:
        """The kept body, if it was read for this row value (DEC-34)."""
        kept = self.bodies.get((self.key(row), self.shows_contents(row)))
        return kept[1] if kept is not None and kept[0] == self.item(row) else None

    def _cached(self, row: Row) -> str | None:
        body = self._cached_body(row)
        return body.text if body is not None else None

    def _start(self, row: Row) -> None:
        self._read_id += 1
        self._reading = self._pane(row)
        self.run_worker(self._read(row, self._reading, self._read_id), group="body", exclusive=True)

    def _drop(self) -> None:
        """Cancel the body read, silently, and drop what's revealed or failed."""
        self.workers.cancel_group(self, "body")
        self._read_id += 1
        self._reading = None
        self.revealing = False
        self._revealed = None
        self._failed = None

    def reset_detail(self) -> None:
        """A refresh: the bodies and chezmoi's config are read again (spec §6, DEC-6)."""
        self.bodies.clear()
        if self._config is not None:
            self._config.cancel()
            self._config = None
        self._drop()
        self.rendered = False
        self._render_detail()

    def _dump_config(self) -> asyncio.Future[ChezmoiConfig]:
        """The effective paths, read once per refresh (DEC-26); a moved-away read
        leaves it running for the next one."""
        if self._config is None:
            self._config = asyncio.ensure_future(self.cheztui.chezmoi.dump_config())
            # Retrieved here too, so a failure no read is waiting for isn't reported.
            self._config.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        return self._config

    def read_masker(self) -> Masker:
        """Read diagnostics: line level, no never_mask exemption (spec §5, DEC-33)."""
        return Masker(self.cheztui.settings.secrets, Path("/"))

    async def _read(self, row: Row, pane: BodyKey, read_id: int) -> None:
        app = self.cheztui
        masker = self.read_masker()
        _, contents, reveal = pane
        item = self.item(row)
        assert item is not None
        try:
            config = await ops.sanitized(asyncio.shield(self._dump_config()), masker, whole=False)
            await self.read_more(row, config)
            missing = self.no_body(row)
            if missing is not None:
                body = DriftBody(missing, False)
            else:
                body = await ops.sanitized(
                    self.read_body(item, config.dest_dir, contents=contents, reveal=reveal),
                    masker,
                    whole=False,
                )
        except ChezmoiError as e:
            if read_id != self._read_id:
                return
            message = ops.mask_diagnostic(masker, ops.failure_message(e), whole=False)
            stderr = e.stderr if isinstance(e, ChezmoiFailed) else ""
            self._reading = None
            self._failed = (pane, message)
            # Logged as it's shown; the log line belongs to refreshes and writes (DEC-34).
            app.record(f"✗ {message}", stderr.rstrip("\n") or message)
            self._render_detail()
            return
        if read_id != self._read_id:
            return
        self._reading = None
        if reveal:
            self._revealed = body.text
        else:
            self.bodies[pane[:2]] = (item, body)
        self._render_detail()

    def on_unmount(self) -> None:
        if self._config is not None:
            with contextlib.suppress(Exception):
                self._config.cancel()

    # --- The actions (spec §6 Drift, *Actions in the TUI*; DEC-35, DEC-42) -----------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in WRITES or action == "full_diff":
            return self.can_write(action)
        return True

    def _chosen(self) -> list[ops.ActionRow]:
        """What an action over the selection takes, as `ops` knows it."""
        items = (self.item(row) for row in self.targets())
        return [item for item in items if isinstance(item, DriftRow | FileEntry)]

    def _current_item(self) -> ops.ActionRow | None:
        row = self.current()
        item = self.item(row) if row is not None else None
        return item if isinstance(item, DriftRow | FileEntry) else None

    def can_write(self, action: str) -> bool:
        """A key works when `ops.eligibility` admits a row it would take, and no
        write is being prepared or run (spec §6 Keys)."""
        if self.cheztui.writing is not None:
            return False
        if action in TARGETS:
            return any(ops.eligibility(TARGETS[action], r) is None for r in self._chosen())
        if action == "fix":
            return any(map(ops.drifted, self._chosen()))
        item = self._current_item()
        if action in CURRENT:
            return item is not None and ops.eligibility(CURRENT[action], item) is None
        return item is not None  # d

    def _prepare(self, action: str) -> None:
        if not self.can_write(action):
            return
        writes = self.cheztui.writes
        # The rows are taken now: a refresh landing while the plan is prepared
        # doesn't change what it names (spec §6 *Prepare*).
        if action in TARGETS:
            rows = self._chosen()
            self.cheztui.start_write(lambda: writes.prepare(TARGETS[action], rows))
        elif action in CURRENT:
            item = self._current_item()
            assert item is not None
            self.cheztui.start_write(lambda: writes.prepare(CURRENT[action], [item]))
        else:
            rows = self._chosen()
            self.cheztui.start_write(lambda: writes.prepare_defaults(rows))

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

    def action_edit_source(self) -> None:
        self._prepare("edit_source")

    def action_merge_selection(self) -> None:
        self._prepare("merge_selection")

    def action_forget(self) -> None:
        self._prepare("forget")

    def action_full_diff(self) -> None:
        """`d`: chezmoi's own diff in the terminal (spec §6 `d`)."""
        item = self._current_item()
        if item is not None and self.can_write("full_diff"):
            self.cheztui.full_diff(item.target)

    # --- `R` (spec §6 Reveal) --------------------------------------------------------

    def left(self) -> None:
        if self.revealing:  # moving away re-masks (spec §5 Secrets)
            self.toggle_reveal()

    @property
    def can_reveal(self) -> bool:
        """The body on screen had something masked, or is revealed (spec §6 Reveal)."""
        row = self.current()
        if row is None:
            return False
        if self.revealing:
            return True
        body = self._cached_body(row)
        return body is not None and body.masked and self._failed is None

    def toggle_reveal(self) -> None:
        if not self.can_reveal:
            return
        reveal = not self.revealing
        self._drop()
        self.revealing = reveal
        self._render_detail()
