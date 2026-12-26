"""cheztui's behaviour, shared by the CLI and the TUI (spec §7, §10).

The Drift model (spec §6 Drift; DEC-14, DEC-15): `drift()` reads chezmoi
and `build_drift()` turns the reads into rows. `build_drift` does no I/O,
so the unit tests and the TUI's fake runner share it. The managed list
(`files()`, `build_files()`) is the same pair for every entry (spec §6
Files).

The write path (spec §5 Write flow; DEC-8, DEC-27 to DEC-30): `WriteOps`
runs the pre-flight, prepares masked plans and executes them, returning
dataclasses that hold only masked text.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import errno
import functools
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tempfile
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import Any, Concatenate, Literal, ParamSpec, TypeVar

from cheztui import special
from cheztui.chezmoi import (
    Chezmoi,
    ChezmoiError,
    ChezmoiFailed,
    DumpEntry,
    EntryState,
    LockHeld,
    ManagedEntry,
    StatusRow,
)
from cheztui.config import AdoptConfig, Config, SecretsConfig
from cheztui.edit import (
    Spec,
    SpecError,
    apply_spec,
    empty_copy,
    sha256,
    split_lines,
    unified_diff,
)
from cheztui.git import Commit, Git, GitError, GitFailed
from cheztui.runner import Completed, Guard, Runner, Stopped, run_subprocess
from cheztui.secrets import MASK, Masker, calls_secret_function
from cheztui.special import (
    IGNORE,
    REMOVE,
    SpecialFile,
    editor_argv,
    has_remove_rules,
    ignore_files,
    remove_rule,
    rule,
    rule_lines,
    rules_file,
    with_rules,
    without_lines,
)

_T = TypeVar("_T")
_P = ParamSpec("_P")

Direction = Literal["you", "src", "both", "run"]
Kind = Literal["file", "dir", "symlink", "script", "remove"]
Fix = Literal["apply", "re-add", "merge"]

# The Drift view's words for each direction (spec §4, §6).
DIRECTION_LABELS: dict[Direction, str] = {
    "both": "both",
    "you": "you→",
    "src": "src→",
    "run": "run",
}

_DIRECTION_ORDER: dict[Direction, int] = {"both": 0, "you": 1, "src": 2, "run": 3}
_TAG_ORDER = ("tmpl", "enc", "exec", "link", "ext", "dir")


@dataclass(frozen=True)
class DriftRow:
    target: Path
    source: Path | None
    direction: Direction
    default_fix: Fix
    columns: str
    tags: tuple[str, ...]
    kind: str | None  # the target-state `type` from `dump`; None with no entry
    fix_overwrites: bool  # the default fix overwrites the user's change (DEC-14)


@dataclass(frozen=True)
class Drift:
    rows: tuple[DriftRow, ...] = ()

    @property
    def verified(self) -> bool:
        """No row has its second status column set (spec §4, DEC-19)."""
        return not self.rows

    @property
    def failing(self) -> tuple[Path, ...]:
        """Every row's target, in the Drift view's sort order (spec §7)."""
        return tuple(row.target for row in self.rows)


def _drift_order(row: DriftRow) -> tuple[int, str]:
    """The Drift view's sort (spec §6 Drift)."""
    return (_DIRECTION_ORDER[row.direction], str(row.target))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def needs_cat(row: StatusRow, entry: DumpEntry | None) -> bool:
    """A file row compared by contents whose dump lost bytes to U+FFFD (spec §6, #11)."""
    return (
        row.first != " "
        and row.second not in (" ", "R")
        and entry is not None
        and entry.type == "file"
        and "�" in (entry.contents or "")
    )


def _unchanged_in_source(
    entry: DumpEntry | None, state: EntryState | None, raw: bytes | None
) -> bool:
    """Whether the target state still matches what chezmoi last wrote (DEC-14, per type)."""
    if entry is None or state is None or state.type != entry.type:
        return False
    match entry.type:
        case "file":
            data = raw if raw is not None else (entry.contents or "").encode()
            return _sha256(data) == state.contents_sha256
        case "symlink":
            return _sha256((entry.linkname or "").encode()) == state.contents_sha256
        case "dir":
            return (
                entry.perm is not None
                and state.mode is not None
                and entry.perm == state.mode & 0o777
            )
        case _:
            # A script row is `run`, and a `git-repo` external (`command`) has
            # no status row; neither has anything spec §6 says to compare.
            return False


def _direction(
    row: StatusRow, entry: DumpEntry | None, state: EntryState | None, raw: bytes | None
) -> Direction:
    if row.second == "R":
        return "run"
    if row.first == " ":
        return "src"
    return "you" if _unchanged_in_source(entry, state, raw) else "both"


def _default_fix(
    row: StatusRow, direction: Direction, kind: str | None, tags: tuple[str, ...]
) -> tuple[Fix, bool]:
    """The first line of spec §6's default-fix table that matches, and whether it overwrites."""
    if direction in ("run", "src") or row.first == "D":
        return "apply", False
    if kind in ("dir", "symlink", None):
        return "apply", True
    if direction == "you" and "tmpl" in tags:
        return "merge", False
    return ("re-add" if direction == "you" else "merge"), False


def _tags(
    relative: str | None,
    entry: DumpEntry | None,
    templates: Mapping[str, ManagedEntry],
    encrypted: Mapping[str, ManagedEntry],
    externals: Mapping[str, ManagedEntry],
) -> tuple[str, ...]:
    """Row tags from the `managed` lists and `dump`, never from source names (DEC-15)."""
    tags = set()
    if relative is not None:
        tags |= {
            tag
            for tag, entries in (("tmpl", templates), ("enc", encrypted), ("ext", externals))
            if relative in entries
        }
    if entry is not None:
        if entry.type == "dir":
            tags.add("dir")
        elif entry.type == "symlink":
            tags.add("link")
        elif entry.type == "file" and entry.perm is not None and entry.perm & 0o111:
            tags.add("exec")
    return tuple(tag for tag in _TAG_ORDER if tag in tags)


def _source(entry: ManagedEntry | None, sourced: Mapping[str, ManagedEntry]) -> Path | None:
    """The entry's source path, or None when it has none of its own (spec §7, DEC-47).

    chezmoi gives a path that doesn't exist for an external, what it unpacks
    and a directory that only holds one, so what has a source comes from
    `managed --exclude=externals` (`sourced`), never from looking for the
    file. A `.chezmoiremove` target is listed with no relative source.
    """
    if entry is None or not entry.source_relative or entry.relative not in sourced:
        return None
    return entry.source_absolute


def build_drift(
    status: Sequence[StatusRow],
    managed: Mapping[str, ManagedEntry],
    templates: Mapping[str, ManagedEntry],
    encrypted: Mapping[str, ManagedEntry],
    externals: Mapping[str, ManagedEntry],
    sourced: Mapping[str, ManagedEntry],
    dump: Mapping[str, DumpEntry],
    entry_state: Mapping[Path, EntryState],
    raw: Mapping[Path, bytes] | None = None,
) -> Drift:
    """Turn chezmoi's reads into Drift rows (spec §6 Drift).

    `managed`, the lists of its templates, encrypted and externals, `sourced`
    (`managed --exclude=externals`) and `dump` are keyed by the relative
    target, `status` and `entry_state` by the absolute one; `managed` joins
    them. `raw` holds `chezmoi cat`'s bytes for the rows `needs_cat` names.
    """
    raw = raw or {}
    by_absolute = {m.absolute: m for m in managed.values()}
    rows = []
    for row in status:
        if row.second == " ":
            continue
        m = by_absolute.get(row.target)
        relative = m.relative if m is not None else None
        entry = dump.get(relative) if relative is not None else None
        direction = _direction(row, entry, entry_state.get(row.target), raw.get(row.target))
        tags = _tags(relative, entry, templates, encrypted, externals)
        kind = entry.type if entry is not None else None
        fix, overwrites = _default_fix(row, direction, kind, tags)
        rows.append(
            DriftRow(
                target=row.target,
                source=_source(m, sourced),
                direction=direction,
                default_fix=fix,
                columns=row.columns,
                tags=tags,
                kind=kind,
                fix_overwrites=overwrites,
            )
        )
    rows.sort(key=_drift_order)
    return Drift(tuple(rows))


_Listed = dict[str, ManagedEntry]


def _afresh(
    read: Callable[Concatenate[Chezmoi, _P], Awaitable[_T]],
) -> Callable[Concatenate[Chezmoi, _P], Coroutine[Any, Any, _T]]:
    """A read of several commands, started over when one had to wait for the lock:
    what the others said may predate the write (spec §10)."""

    @functools.wraps(read)
    async def started_over(chezmoi: Chezmoi, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        return await chezmoi.afresh(lambda cz: read(cz, *args, **kwargs))

    return started_over


async def _managed_lists(chezmoi: Chezmoi) -> tuple[_Listed, _Listed, _Listed, _Listed, _Listed]:
    """The `managed` lists Drift and Files both read: everything, the templates,
    the encrypted, the externals, and everything but the externals (DEC-47)."""
    return await asyncio.gather(
        chezmoi.managed(),
        chezmoi.templates(),
        chezmoi.managed(["encrypted"]),
        chezmoi.managed(["externals"]),
        chezmoi.managed(exclude=["externals"]),
    )


@_afresh
async def drift(chezmoi: Chezmoi) -> Drift:
    """Read chezmoi and build the Drift model; with no drift, `status` is the only call."""
    status = [row for row in await chezmoi.status() if row.second != " "]
    if not status:
        return Drift()
    targets = [row.target for row in status]
    chezmoi = sharing(chezmoi)
    (managed, templates, encrypted, externals, sourced), dump, entry_state = await asyncio.gather(
        _managed_lists(chezmoi), chezmoi.dump(targets), chezmoi.entry_state()
    )
    by_absolute = {m.absolute: m.relative for m in managed.values()}
    to_cat = [
        row.target
        for row in status
        if row.target in by_absolute and needs_cat(row, dump.get(by_absolute[row.target]))
    ]
    raw = dict(zip(to_cat, await asyncio.gather(*map(chezmoi.cat, to_cat)), strict=True))
    return build_drift(
        status, managed, templates, encrypted, externals, sourced, dump, entry_state, raw
    )


# --- The managed list (spec §6 Files, §7 `files`; DEC-15, DEC-47) ------------


@dataclass(frozen=True)
class FileEntry:
    """One managed entry, as `cheztui files` and the Files view list it."""

    target: Path
    relative: str  # under the destination, `/`-separated
    source: Path | None
    kind: Kind
    tags: tuple[str, ...]
    row: DriftRow | None = None  # its Drift row, when it has drifted

    @property
    def drift(self) -> Direction | None:
        return self.row.direction if self.row is not None else None


# What an action takes: a Drift row, or a managed entry, which Files also
# lists when it is in sync (spec §6 Files; DEC-42, DEC-48).
ActionRow = DriftRow | FileEntry


def build_files(
    drift: Drift,
    managed: Mapping[str, ManagedEntry],
    templates: Mapping[str, ManagedEntry],
    encrypted: Mapping[str, ManagedEntry],
    externals: Mapping[str, ManagedEntry],
    sourced: Mapping[str, ManagedEntry],
    kinds: Mapping[Kind, Mapping[str, ManagedEntry]],
    dump: Mapping[str, DumpEntry],
) -> tuple[FileEntry, ...]:
    """Every managed entry, by absolute target in code-point order.

    `kinds` holds the `managed --include` lists for `remove`, `script`, `dir`
    and `symlink`; anything in none of them is a file. `dump` leaves out what
    renders to nothing and remove targets, so it only adds tags. A drifted
    entry takes its Drift row's tags, so the two lists can't disagree.
    """
    rows = {row.target: row for row in drift.rows}
    entries = []
    for relative, m in managed.items():
        row = rows.get(m.absolute)
        kind: Kind = next(
            (k for k in ("remove", "script", "dir", "symlink") if relative in kinds.get(k, ())),
            "file",
        )
        tags = (
            row.tags
            if row is not None
            else _tags(relative, dump.get(relative), templates, encrypted, externals)
        )
        entries.append(
            FileEntry(m.absolute, relative, _source(m, sourced), kind, tags, row),
        )
    entries.sort(key=lambda e: str(e.target))
    return tuple(entries)


@_afresh
async def files(chezmoi: Chezmoi, drifted: Awaitable[Drift] | None = None) -> tuple[FileEntry, ...]:
    """Read chezmoi and build the managed list.

    `drifted` is a Drift read already under way, so that one refresh reads it
    once (DEC-6); the `managed` lists it shares are run once too when both
    were given the same `sharing` wrapper.
    """
    chezmoi = sharing(chezmoi)
    kinds: dict[Kind, str] = {
        "remove": "remove",
        "script": "scripts",
        "dir": "dirs",
        "symlink": "symlinks",
    }

    async def found() -> Drift:
        return await (drifted if drifted is not None else drift(chezmoi))

    async def by_kind() -> dict[Kind, dict[str, ManagedEntry]]:
        lists = await asyncio.gather(*(chezmoi.managed([i]) for i in kinds.values()))
        return dict(zip(kinds, lists, strict=True))

    rows, (managed, templates, encrypted, externals, sourced), of_kind, dump = await asyncio.gather(
        found(),
        _managed_lists(chezmoi),
        by_kind(),
        # Every file's contents, decrypted ones too: only tags are kept.
        chezmoi.dump(),
    )
    return build_files(rows, managed, templates, encrypted, externals, sourced, of_kind, dump)


def sharing(chezmoi: Chezmoi) -> Chezmoi:
    """`chezmoi` running each distinct `managed` call once, for one refresh's reads (DEC-6).

    Only `managed` is kept: the other reads carry file contents.
    """
    calls: dict[tuple[str, ...], asyncio.Future[Completed]] = {}
    runner = chezmoi.runner
    command = len(chezmoi.argv())

    async def run(
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> Completed:
        if list(argv[command : command + 1]) != ["managed"]:
            return await runner(argv, cwd=cwd, env=env, stdin=stdin)
        key = tuple(argv)
        if key not in calls:
            calls[key] = asyncio.ensure_future(runner(argv, cwd=cwd, env=env, stdin=stdin))
        return await calls[key]

    return replace(chezmoi, runner=run)


# --- What isn't managed (spec §6 Adopt, §7 `unmanaged`) -------------------------


UnmanagedKind = Literal["file", "dir", "symlink", "other"]


@dataclass(frozen=True)
class UnmanagedEntry:
    """Something chezmoi doesn't manage; a directory with nothing managed in it is one entry."""

    target: Path
    kind: UnmanagedKind  # `other`: a pipe, a socket or a device, which chezmoi can't add


class PathError(Exception):
    """A path given, or an `adopt.roots` entry, that can't be looked under (CLI exit 2)."""


def adopt_roots(adopt: AdoptConfig, dest_dir: Path) -> tuple[Path, ...]:
    """`adopt.roots` that exist, `~` being the destination (spec §9, DEC-26)."""
    roots = []
    for text in adopt.roots:
        path = dest_dir if text == "~" else dest_dir / text.removeprefix("~/")
        path = Path(os.path.normpath(path))
        if not path.is_relative_to(dest_dir):
            raise PathError(f"adopt.roots: {text} is outside {display_target(dest_dir)}")
        if os.path.lexists(path):
            roots.append(path)
    return tuple(roots)


def _given_roots(paths: Sequence[str | Path], dest_dir: Path) -> tuple[Path, ...]:
    """The command line's paths, which unlike a configured root must exist (spec §7)."""
    roots = tuple(map(normalize_target, paths))
    for path in roots:
        if not path.is_relative_to(dest_dir):
            raise PathError(f"{display_target(path)} is outside {display_target(dest_dir)}")
        if not os.path.lexists(path):
            raise PathError(f"{display_target(path)} doesn't exist")
    return roots


def unmanaged_kind(target: Path) -> UnmanagedKind | None:
    """What is on disk at `target`, a symlink not followed, or None when nothing is."""
    try:
        mode = os.lstat(target).st_mode
    except OSError:
        return None
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "dir"
    return "file" if stat.S_ISREG(mode) else "other"


def _unmanaged_entries(listed: Iterable[Path]) -> tuple[UnmanagedEntry, ...]:
    """The paths chezmoi listed, by path in code-point order, each once.

    Overlapping paths make chezmoi list a directory and something in it; the
    directory covers both.
    """
    kinds = {path: unmanaged_kind(path) for path in listed}
    dirs = {path for path, kind in kinds.items() if kind == "dir"}
    return tuple(
        UnmanagedEntry(path, kind)
        for path, kind in sorted(kinds.items(), key=lambda item: str(item[0]))
        if kind is not None and not any(p in dirs for p in path.parents)
    )


async def removed_targets(chezmoi: Chezmoi) -> frozenset[Path]:
    """What chezmoi deletes on the next apply because of a remove rule.

    chezmoi says the same of an extra in an exact directory, and nothing tells
    the two apart, so with no `.chezmoiremove` in the source there are none.
    """
    _, files = await special_files(chezmoi)
    if not has_remove_rules(files):
        return frozenset()
    return frozenset(m.absolute for m in (await chezmoi.managed(["remove"])).values())


def _inside(path: Path, dirs: Collection[Path]) -> Path | None:
    """The one of `dirs` that `path` is in, or None."""
    return next((p for p in path.parents if p in dirs), None)


async def _unmanaged_under(chezmoi: Chezmoi, roots: Sequence[Path]) -> tuple[UnmanagedEntry, ...]:
    """What is unmanaged under `roots`, less what is in a directory a remove rule
    deletes, which chezmoi lists all the same (DEC-53)."""
    listed, removed = await asyncio.gather(chezmoi.unmanaged(*roots), removed_targets(chezmoi))
    return _unmanaged_entries(p for p in listed if _inside(p, removed) is None)


@_afresh
async def unmanaged(
    chezmoi: Chezmoi, adopt: AdoptConfig, paths: Sequence[str | Path] = ()
) -> tuple[UnmanagedEntry, ...]:
    """What chezmoi doesn't manage under `paths`, else under `adopt.roots`."""
    dest_dir = (await chezmoi.dump_config()).dest_dir
    roots = _given_roots(paths, dest_dir) if paths else adopt_roots(adopt, dest_dir)
    return await _unmanaged_under(chezmoi, roots)


@dataclass(frozen=True)
class Unmanaged:
    """What the Adopt view lists: the entries, and what is in the directories opened."""

    dest_dir: Path
    entries: tuple[UnmanagedEntry, ...]
    children: Mapping[Path, tuple[UnmanagedEntry, ...]] = field(default_factory=dict)
    failed: Mapping[Path, ChezmoiError] = field(default_factory=dict)  # by directory


@_afresh
async def read_adopt(chezmoi: Chezmoi, adopt: AdoptConfig, opened: Collection[Path]) -> Unmanaged:
    """What is unmanaged under `adopt.roots`, with the children of each directory
    in `opened` that is still listed. One that can't be read fails alone."""
    dest_dir = (await chezmoi.dump_config()).dest_dir
    try:
        roots = adopt_roots(adopt, dest_dir)
    except PathError as e:
        raise ChezmoiError(str(e)) from e
    entries = await _unmanaged_under(chezmoi, roots)
    children: dict[Path, tuple[UnmanagedEntry, ...]] = {}
    failed: dict[Path, ChezmoiError] = {}

    async def look_in(level: Iterable[UnmanagedEntry]) -> None:
        for entry in level:
            if entry.kind == "dir" and entry.target in opened:
                try:
                    found = await unmanaged_children(chezmoi, entry.target)
                except ChezmoiError as e:
                    failed[entry.target] = e
                else:
                    children[entry.target] = found
                    await look_in(found)

    await look_in(entries)
    return Unmanaged(dest_dir, entries, children, failed)


async def unmanaged_children(chezmoi: Chezmoi, directory: Path) -> tuple[UnmanagedEntry, ...]:
    """What is directly in an unmanaged directory, less what chezmoi ignores.

    chezmoi lists such a directory as one entry, so its children come from
    disk, and chezmoi is asked about each by name.
    """

    def children() -> list[Path]:
        with os.scandir(directory) as found:
            return [Path(child.path) for child in found]

    try:
        listed = await asyncio.to_thread(children)
    except OSError as e:
        raise ChezmoiError(f"can't list {display_target(directory)}: {e.strerror}") from e
    kept = set(await chezmoi.unmanaged(*listed))
    return _unmanaged_entries(path for path in listed if path in kept)


def target_size(target: Path) -> int | None:
    """A regular file's size in the destination, or None when there is none there."""
    try:
        found = os.lstat(target)
    except OSError:
        return None
    return found.st_size if stat.S_ISREG(found.st_mode) else None


async def last_commit(
    working_tree: Path, source: Path, *, git_runner: Runner = run_subprocess
) -> tuple[Commit, str] | None:
    """The last commit touching the source file and its date, or None (spec §6 Files)."""
    return await Git(git_runner, work_tree=working_tree).last_commit(source)


# --- The header's read (spec §4 Frame details, DEC-33) -----------------------


@dataclass(frozen=True)
class RepoState:
    source_dir: Path
    branch: str | None  # None when HEAD is detached
    ahead_behind: tuple[int, int] | None  # None with no upstream or before the first commit
    uncommitted: int  # porcelain entries in the working tree


async def repo_state(chezmoi: Chezmoi, *, git_runner: Runner = run_subprocess) -> RepoState:
    """Read the header's source, branch, ahead/behind and cleanliness (spec §4).

    `dump-config` first, then git in its `workingTree`, the three git reads
    at once. Errors propagate unmasked, as `drift()`'s do; front ends mask them.
    """
    config = await chezmoi.dump_config()
    git = Git(git_runner, work_tree=config.working_tree)
    branch, ahead_behind, stray = await asyncio.gather(
        git.branch(), git.ahead_behind(), git.porcelain()
    )
    return RepoState(config.source_dir, branch, ahead_behind, len(stray))


# --- The watch set (spec §5 Watching in the TUI, DEC-37) ---------------------


async def watch_targets(chezmoi: Chezmoi) -> tuple[Path, ...]:
    """The managed targets a watcher watches, sorted: every one but the scripts,
    which have no target (spec §5 *What is watched*).

    Read on its own, since the Drift read reads `managed` only when something
    drifted. Errors propagate unmasked, as `drift()`'s do.
    """
    managed = await chezmoi.managed(exclude=["scripts"])
    return tuple(sorted(entry.absolute for entry in managed.values()))


# --- The Drift detail's reads (spec §6 Rows and detail in the TUI; DEC-34) ---


MODIFY_TEMPLATE = "chezmoi:modify-template"


async def masking_reasons(
    chezmoi: Chezmoi, masker: Masker, target: Path, source: Path | None, tags: Sequence[str]
) -> tuple[str, ...]:
    """A target's whole-masking reasons: `encrypted`, `always_mask`, `secret_template`.

    The one classification the write preview and the Drift detail share
    (spec §5 Secrets, Drift command plans; DEC-10, DEC-17, DEC-26, DEC-34).
    """
    reasons = []
    if "enc" in tags:
        reasons.append("encrypted")
    if masker.masks_whole(target):
        reasons.append("always_mask")
    template = "tmpl" in tags
    # chezmoi lists a `modify_` file with a `chezmoi:modify-template` line as no
    # template, so any other file's source is read for one (#120), unless the
    # body is masked whole already. A directory has no source text.
    if source is not None and (template or (not reasons and source.is_file())):
        # The literal source, transient: rendering can't map a line to a call.
        text = await sanitized(chezmoi.source_text(source), None, whole=True)
        if (template or MODIFY_TEMPLATE in text) and calls_secret_function(text):
            reasons.append("secret_template")
    return tuple(reasons)


_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _kind(line: str) -> str:
    """A hunk line's kind: `+`, `-`, `\\` (no newline at end of file), else context."""
    return line[0] if line[:1] in ("+", "-", "\\") else " "


def _hunk_range(start: int, count: int) -> str:
    # A count of 1 is left out, as chezmoi's diff prints it.
    return str(start) if count == 1 else f"{start},{count}"


def _cut_hunk(header: str, body: list[str], context: int) -> list[str]:
    """One hunk cut to `context` lines around its changes (spec §6 Drift).

    `header` is its `@@` line and `body` its lines, each with its ending.
    """
    match = _HUNK_HEADER.match(header)
    assert match is not None
    suffix = header[match.end() :]  # anything after the second `@@`, and the ending
    # The next old and new line numbers; a zero count's start is the line before.
    old = int(match[1]) + (match[2] == "0")
    new = int(match[3]) + (match[4] == "0")
    # Each line with the old and new line numbers it starts at, and the lines it
    # carries: a `\\ No newline at end of file` line goes with the line before.
    lines: list[tuple[str, int, int, list[str]]] = []
    for line in body:
        kind = _kind(line)
        if kind == "\\" and lines:
            lines[-1][3].append(line)
            continue
        lines.append((kind, old, new, [line]))
        old += kind in " -"
        new += kind in " +"
    changes = [i for i, (kind, *_) in enumerate(lines) if kind in "+-"]
    if not changes:
        return [header, *body]
    groups = [[changes[0], changes[0]]]
    for i in changes[1:]:
        if i - groups[-1][1] - 1 > 2 * context:
            groups.append([i, i])
        else:
            groups[-1][1] = i
    out: list[str] = []
    for first, last in groups:
        piece = lines[max(first - context, 0) : last + context + 1]
        old_at, new_at = piece[0][1], piece[0][2]
        old_count = sum(kind in " -" for kind, *_ in piece)
        new_count = sum(kind in " +" for kind, *_ in piece)
        # A zero count's start is the line before, as in any unified diff.
        old_range = _hunk_range(old_at if old_count else old_at - 1, old_count)
        new_range = _hunk_range(new_at if new_count else new_at - 1, new_count)
        out.append(f"@@ -{old_range} +{new_range} @@{suffix}")
        out += [text for *_, texts in piece for text in texts]
    return out


def cut_context(diff: str, context: int) -> str:
    """Cut a unified diff to `context` lines of context (spec §6 Drift, `ui.diff_context`).

    chezmoi's built-in diff has three; with fewer, each hunk keeps at most
    `context` before its first change and after its last, and a longer run
    between two changes splits it, each piece with its `@@` line recomputed.
    Lines outside hunks pass through; with `context` of 3 or more the diff
    comes back unchanged (DEC-34).
    """
    if context >= 3:
        return diff
    lines = split_lines(diff)
    out: list[str] = []
    i = 0
    while i < len(lines):
        match = _HUNK_HEADER.match(lines[i])
        if match is None:
            out.append(lines[i])
            i += 1
            continue
        header = lines[i]
        # The hunk's extent comes from its counts, as masking reads it (spec §5
        # Secrets): a missing count is 1, an empty line is empty context.
        old = int(match[2]) if match[2] is not None else 1
        new = int(match[4]) if match[4] is not None else 1
        body: list[str] = []
        i += 1
        while i < len(lines):
            line = lines[i]
            kind = _kind(line)
            if kind != "\\":
                if old <= 0 and new <= 0:
                    break
                if line[:1] not in (" ", "+", "-") and line.rstrip("\r\n"):
                    break  # not a hunk line: the diff is cut short
                old -= kind in " -"
                new -= kind in " +"
            body.append(line)
            i += 1
        out += _cut_hunk(header, body, context)
    return "".join(out)


@dataclass(frozen=True)
class DriftBody:
    """A Drift row's detail body as the pane shows it (spec §6 Rows and detail in the TUI)."""

    text: str
    masked: bool  # something in it was masked


async def drift_body(
    chezmoi: Chezmoi,
    secrets: SecretsConfig,
    row: DriftRow | FileEntry,
    dest_dir: Path,
    *,
    context: int,
    rendered: bool = False,
    reveal: bool = False,
) -> DriftBody:
    """The row's diff, masked as a diff and then cut, or with `rendered` its
    rendered output, masked as a body and not cut (spec §6; DEC-34).

    Masking uses the write preview's classification, with the globs against
    `dest_dir` (DEC-26); `reveal` skips it. Errors propagate unmasked, as
    `drift()`'s do; front ends mask them.
    """
    if rendered:
        data = await chezmoi.cat(row.target)
        if b"\0" in data:
            return DriftBody(f"(binary, {len(data)} bytes)", False)
        text = _decode(data)
    else:
        text = await chezmoi.diff(row.target)
    if reveal:
        return DriftBody(text if rendered else cut_context(text, context), False)
    masker = Masker(secrets, dest_dir)
    reasons = await masking_reasons(chezmoi, masker, row.target, row.source, row.tags)
    done = masker.mask(text, row.target, diff=not rendered, whole=bool(reasons))
    if rendered:
        return DriftBody(done.text, done.masked)
    # Masked is decided on what is shown: a value masked on a context line the
    # cut drops leaves nothing to reveal (#40). The unmasked cut is transient.
    shown = cut_context(done.text, context)
    return DriftBody(shown, done.masked and shown != cut_context(text, context))


# --- Special files (spec §6 Files *Special files*; DEC-13, DEC-43) -----------


async def special_files(chezmoi: Chezmoi) -> tuple[Path, tuple[SpecialFile, ...]]:
    """The source root and chezmoi's own files under it, a broken one or not."""
    root = await chezmoi.source_path()
    return root, await asyncio.to_thread(special.find, root)


def special_body(
    secrets: SecretsConfig, file: SpecialFile, dest_dir: Path, *, reveal: bool = False
) -> DriftBody:
    """A special file's text, masked as any other body; the globs match its own path."""
    try:
        data = file.path.read_bytes()
    except OSError as e:
        raise ChezmoiError(f"can't read {file.relative}: {e.strerror}") from e
    if b"\0" in data:
        return DriftBody(f"(binary, {len(data)} bytes)", False)
    if reveal:
        return DriftBody(_decode(data), False)
    masker = Masker(secrets, dest_dir)
    done = masker.mask(_decode(data), file.path, whole=masker.masks_whole(file.path))
    return DriftBody(done.text, done.masked)


# --- The ignore rules in effect (spec §6 Adopt *Ignore rules*; DEC-45) ---------


@dataclass(frozen=True)
class IgnoreRule:
    """One pattern of an ignore file, as chezmoi reads it on this machine."""

    file: SpecialFile
    text: str = field(repr=False)  # unmasked: transient, never shown (DEC-30)
    shown: str  # masked, on one line
    nth: int = 0  # among the file's rules that say the same

    @property
    def key(self) -> Path:
        """What tells it from any other, in a list keyed by paths: not a real path, and
        not what it says, which may be a secret."""
        return self.file.path / f"{_sha256(os.fsencode(self.text))}-{self.nth}"


@dataclass(frozen=True)
class IgnoreFile:
    file: SpecialFile
    rules: tuple[IgnoreRule, ...] = ()
    error: ChezmoiError | None = None  # masked: it doesn't render, or can't be read


async def ignore_rules(chezmoi: Chezmoi, secrets: SecretsConfig) -> tuple[IgnoreFile, ...]:
    """Every ignore file of the source with its rules; one that fails, fails alone."""
    (_, files), config = await asyncio.gather(special_files(chezmoi), chezmoi.dump_config())
    masker = Masker(secrets, config.dest_dir)

    async def read(file: SpecialFile) -> IgnoreFile:
        try:
            data = await asyncio.to_thread(file.path.read_bytes)
        except OSError as e:
            return IgnoreFile(file, error=ChezmoiError(f"can't read {file.relative}: {e.strerror}"))
        try:
            return IgnoreFile(file, await _rules_of(chezmoi, masker, file, data))
        except ChezmoiError as e:
            return IgnoreFile(file, error=e)

    return tuple([await read(file) for file in ignore_files(files)])


def _rules_masking(masker: Masker, file: Path, data: bytes) -> tuple[str, ...]:
    """Why what a rules file renders to is masked whole: a rendered line can't be
    mapped back to a password-manager call (spec §5 Secrets)."""
    if masker.masks_whole(file):
        return ("always_mask",)
    return ("secret_template",) if calls_secret_function(_decode(data)) else ()


async def _render_rules(chezmoi: Chezmoi, masker: Masker, file: Path, data: bytes) -> str:
    whole = bool(_rules_masking(masker, file, data))
    return os.fsdecode(await sanitized(chezmoi.render(data), masker, whole=whole))


async def _rules_of(
    chezmoi: Chezmoi, masker: Masker, file: SpecialFile, data: bytes
) -> tuple[IgnoreRule, ...]:
    text = await _render_rules(chezmoi, masker, file.path, data)
    whole = bool(_rules_masking(masker, file.path, data))
    # Masking keeps every line ending, so the lines still pair up at `\n`.
    masked = masker.mask(text, file.path, whole=whole).text.split("\n")
    seen: dict[str, int] = {}
    rules = []
    for i, said in rule_lines(text):
        nth = seen[said] = seen.get(said, -1) + 1
        shown = _one_line(_decode(os.fsencode(special.rule_on(masked[i])))) or MASK
        rules.append(IgnoreRule(file, said, shown, nth))
    return tuple(rules)


# --- An unmanaged file's contents (spec §6 Adopt *Detail*) ---------------------

BODY_LIMIT = 256 * 1024  # bytes; a home directory holds databases and archives too


async def unmanaged_body(
    secrets: SecretsConfig, entry: UnmanagedEntry, dest_dir: Path, *, reveal: bool = False
) -> DriftBody:
    """A file's contents from disk, masked as any other body."""
    data = await asyncio.to_thread(_read_regular, entry.target)
    if isinstance(data, int):
        return DriftBody(f"({data} bytes: too big to show)", False)
    if b"\0" in data:
        return DriftBody(f"(binary, {len(data)} bytes)", False)
    if reveal:
        return DriftBody(_decode(data), False)
    masker = Masker(secrets, dest_dir)
    # Under a symlinked directory, a glob may name the file by its real path.
    whole = any(map(masker.masks_whole, _behind(entry.target, dest_dir)))
    done = masker.mask(_decode(data), entry.target, whole=whole)
    return DriftBody(done.text, done.masked)


def _read_regular(path: Path) -> bytes | int:
    """The file's bytes, or its size when it is past `BODY_LIMIT`.

    Whatever is at the path by now: a pipe is opened without waiting for the
    other end and never read, and a symlink isn't followed.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            found = os.fstat(fd)
            if not stat.S_ISREG(found.st_mode):
                raise ChezmoiError(f"{display_target(path)} isn't a regular file now")
            data = file.read(BODY_LIMIT + 1)
    except OSError as e:
        raise ChezmoiError(f"can't read {display_target(path)}: {e.strerror}") from e
    return data if len(data) <= BODY_LIMIT else max(found.st_size, len(data))


# --- The write path (spec §5 Write flow; DEC-8, DEC-27 to DEC-30) ------------

Action = Literal[
    "apply",
    "re-add",
    "forget",
    "destroy",
    "chattr",
    "edit",
    "edit-source",
    "merge",
    "add",
    "edit-special",  # from here on, not one chezmoi command (spec §5 Special files)
    "ignore",
    "remove",  # a `.chezmoiremove` rule (DEC-46)
    "unignore",
]

# The arguments after the global flags and before the targets (spec §5 Drift
# command plans, DEC-16, DEC-28).
ACTION_ARGS: dict[Action, tuple[str, ...]] = {
    "apply": ("apply", "--force", "--recursive=false"),
    "re-add": ("re-add", "--recursive=false"),
    "forget": ("forget", "--force"),
    "destroy": ("destroy", "--force"),
    "chattr": ("chattr",),  # then `--` and the plan's modifiers
    "edit": ("edit", "--apply"),
    # The flags hold against `edit.apply` and `edit.watch` in chezmoi's config.
    "edit-source": ("edit", "--apply=false", "--watch=false"),
    "merge": ("merge",),
    "add": ("add",),
}
INTERACTIVE: frozenset[Action] = frozenset(
    {"edit", "edit-source", "edit-special", "merge"}
)  # DEC-4
ONE_TARGET: frozenset[Action] = frozenset({"edit", "edit-source"})
# chezmoi changes files for these before it takes its state's lock, so one that
# finds it held fails half done, with nothing committed (#141).
CHANGES_BEFORE_LOCK: frozenset[Action] = frozenset({"re-add", "forget", "destroy", "edit", "add"})
PREVIEW_FLAGS = ("--dry-run", "--verbose", "--no-pager", "--color=false", "--use-builtin-diff")

# What the attribute picker sets, by kind, in the order it lists them (spec §6
# Files *Attributes*). None changes what an entry is (DEC-49).
Attribute = Literal[
    "private",
    "readonly",
    "executable",
    "empty",
    "template",
    "encrypted",
    "create",
    "exact",
    "once",
    "onchange",
    "before",
    "after",
]
KIND_ATTRIBUTES: dict[Kind, tuple[Attribute, ...]] = {
    "file": ("private", "readonly", "executable", "empty", "template", "encrypted", "create"),
    "dir": ("private", "readonly", "exact"),
    "symlink": ("template",),
    "script": ("once", "onchange", "before", "after"),
    "remove": (),
}
# What `chezmoi add` can be told, in the order the picker lists it (spec §6 Adopt).
AddFlag = Literal["template", "encrypt", "create", "exact", "follow"]
ADD_FLAGS: tuple[AddFlag, ...] = ("template", "encrypt", "create", "exact", "follow")
FILE_FLAGS: frozenset[AddFlag] = frozenset({"template", "encrypt", "create"})
TEMPLATE_SCRIPT = "a template script: chezmoi would stop rendering it"  # DEC-50
# Setting one of a pair unsets the other.
EXCLUSIVE: tuple[tuple[Attribute, Attribute], ...] = (("once", "onchange"), ("before", "after"))


@dataclass(frozen=True)
class Preflight:
    """The effective chezmoi paths and the source tree's state (spec §5 Pre-flight; DEC-8)."""

    source_dir: Path
    dest_dir: Path
    working_tree: Path
    auto_commit: bool  # git.autocommit or git.autopush (DEC-23)
    stray: tuple[str, ...]  # uncommitted paths, relative to the working tree
    edit_command: str = ""
    edit_args: tuple[str, ...] = ()
    auto_push: bool = False
    temp_dir: Path | None = None

    @property
    def blocked(self) -> bool:
        """chezmoi would sweep the stray files into its commit."""
        return self.auto_commit and bool(self.stray)

    @property
    def warns(self) -> bool:
        """Stray files are listed as a warning, not a block (DEC-8)."""
        return not self.auto_commit and bool(self.stray)

    def sparing(self, path: Path) -> Preflight:
        """Without `path` among the stray files: its own uncommitted change doesn't
        block editing a special file (DEC-51)."""
        own = _in_tree(path, self.working_tree)
        return replace(self, stray=tuple(s for s in self.stray if s != own))

    def same_paths(self, other: Preflight) -> bool:
        """A changed source, destination or working tree needs a new plan (DEC-27)."""
        return (self.source_dir, self.dest_dir, self.working_tree) == (
            other.source_dir,
            other.dest_dir,
            other.working_tree,
        )


@dataclass(frozen=True)
class Rules:
    """Lines to add at the end of a rules file, if it is still what was previewed."""

    file: Path
    before: str | None  # the previewed file's sha256; None: there was none
    lines: tuple[str, ...]
    # For entries chezmoi doesn't manage to begin with: what each was at the preview.
    kinds: tuple[UnmanagedKind, ...] = ()


@dataclass(frozen=True)
class RulesOut:
    """Lines to take out of a rules file, if it is still what was previewed."""

    file: Path
    before: str | None  # the previewed file's sha256
    lines: tuple[int, ...]  # by index
    shown: tuple[str, ...]


@dataclass(frozen=True)
class WriteCommand:
    """One chezmoi call: exact argv, run without a shell (spec §5 Preparation and execution).

    Changing rules has no command, so no argv: `rules` or `rules_out` says what
    is written.
    """

    action: Action
    targets: tuple[Path, ...]
    argv: tuple[str, ...]  # the full argv, global flags included
    interactive: bool
    env: tuple[tuple[str, str], ...] = ()
    rules: Rules | None = None
    rules_out: RulesOut | None = None
    refuse_drift: bool = False  # a scripted edit's, without --allow-drift (spec §8)

    @property
    def name(self) -> str:
        """What it acts on, as a result's line names it."""
        if self.rules_out is None:
            return targets_text(self.targets)
        shown = self.rules_out.shown
        return f"rule {shown[0]}" if len(shown) == 1 else f"{len(shown)} rules"

    @property
    def display(self) -> str:
        """What a preview says will run."""
        if self.rules_out is not None:
            shown = "  ".join(self.rules_out.shown)
            return f"take out of {display_target(self.rules_out.file)}: {shown}"
        if self.rules is not None:
            return f"add to {display_target(self.rules.file)}: {'  '.join(self.rules.lines)}"
        return shlex.join(self.argv)


@dataclass(frozen=True)
class WriteEntry:
    """One target in a plan, with its masked preview (spec §5 Drift command plans)."""

    target: Path
    source: Path | None
    action: Action
    selected: bool
    diff: str | None = None  # masked dry-run output; None when not previewed
    # Whole-masking reasons: encrypted, always_mask, secret_template, secret (chezmoi found one).
    masking: tuple[str, ...] = ()
    overwrites: bool = False  # applying it overwrites the user's change (DEC-16)
    excluded: str | None = None  # why the action can't take it
    implied_by: Path | None = None  # the forgotten directory this descendant goes with
    deletes: bool = False  # applying it deletes the target (DEC-16)
    direction: Direction | None = None
    warnings: tuple[str, ...] = ()  # what else running it, or the next apply, does
    label: str = ""  # masked; what a rule says, whose `target` is only a key

    @property
    def name(self) -> str:
        return self.label or display_target(self.target)


_NOTES: dict[Action, str] = {
    "destroy": "Deletes it from this machine, the source and chezmoi's state."
    " Other machines keep their copy.",
    "chattr": "Only the source changes; the target follows on the next apply.",
    "ignore": "chezmoi leaves it alone from now on. The target and its source both stay.",
    "remove": "Every machine deletes its copy on its next apply, a directory with everything"
    " in it, ignored files included. The repo holds no copy. Here nothing is deleted until"
    " you apply it, from Drift.",
    "unignore": "What a rule hid is managed, or listed as unmanaged, again, so the next apply"
    " may write it. No file changes now.",
}
_NO_SOURCE_NOTE = "chezmoi leaves it alone from now on. Nothing is deleted."


@dataclass(frozen=True)
class WritePlan:
    """A prepared write: data for a preview, never authorization to skip pre-flight (DEC-27)."""

    preflight: Preflight
    entries: tuple[WriteEntry, ...] = ()
    commands: tuple[WriteCommand, ...] = ()
    error: str | None = None  # masked short error: a preview failed
    diagnostic: str = ""  # its full masked output
    apply_all: bool = False
    prefix: tuple[str, ...] = field(default=(), repr=False)  # chezmoi's argv before the command
    modifiers: str = ""  # `chattr`'s, comma-separated
    flags: tuple[str, ...] = ()  # `add`'s, as arguments

    @property
    def blocked(self) -> bool:
        return self.preflight.blocked or self.error is not None

    @property
    def notes(self) -> tuple[str, ...]:
        """What the preview says about the whole plan (spec §5 Destroy, §6 Files)."""
        taken = [e for e in self.entries if e.excluded is None]
        actions = {e.action for e in taken}
        notes = _NOTES
        if all(e.source is None for e in taken):
            notes = {**_NOTES, "ignore": _NO_SOURCE_NOTE}
        return tuple(note for action, note in notes.items() if action in actions)

    @property
    def confirm_word(self) -> str | None:
        """What has to be typed before it runs, or None when `enter` is enough (DEC-44)."""
        return "destroy" if any(c.action == "destroy" for c in self.commands) else None

    @property
    def needs_confirmation(self) -> bool:
        """Apply-all always does, even with nothing ticked, so its rows can be
        ticked; so does any other plan with a non-interactive action, even
        with every row left out of it, so the preview names them. Only
        interactive-only plans open no modal (spec §6 The preview modal, DEC-4)."""
        return (
            self.apply_all
            or any(not c.interactive for c in self.commands)
            or any(e.action not in INTERACTIVE for e in self.entries)
        )

    @property
    def dry_run(self) -> bool:
        return "--dry-run" in self.prefix

    def with_selection(self, targets: Iterable[Path]) -> WritePlan:
        """The plan re-ticked to exactly `targets`, previews kept (spec §5, DEC-16).

        Excluded entries stay unticked, and a forgotten directory's other
        descendants follow their directory's tick (DEC-28).
        """
        chosen = set(targets)
        top = {
            e.target
            for e in self.entries
            if e.implied_by is None and e.excluded is None and e.target in chosen
        }
        entries = tuple(
            replace(
                e,
                selected=e.excluded is None
                and (e.implied_by in top if e.implied_by is not None else e.target in top),
            )
            for e in self.entries
        )
        commands = _commands(entries, self.prefix, self.modifiers, self.flags)
        return replace(self, entries=entries, commands=commands)


@dataclass(frozen=True)
class Attributes:
    """What the picker starts from: the attributes every entry it takes can have,
    each set, unset, or None where only some have it (spec §6 Files *Attributes*).

    `plan` holds the entries, the left-out ones with their reason, and no command;
    when it is blocked nothing was read.
    """

    plan: WritePlan
    state: tuple[tuple[Attribute, bool | None], ...] = ()

    @property
    def taken(self) -> tuple[Path, ...]:
        return tuple(e.target for e in self.plan.entries if e.excluded is None)


@dataclass(frozen=True)
class AddChoice:
    """What the add picker offers: the flags every entry it takes can have (spec §6 Adopt).

    `plan` holds the entries, the left-out ones with their reason, and no
    command; when it is blocked nothing is offered.
    """

    plan: WritePlan
    offered: tuple[AddFlag, ...] = ()
    needs_follow: bool = False  # a symlink among them: a file's flags only along with `follow`

    @property
    def taken(self) -> tuple[Path, ...]:
        return _added(self.plan.entries)


Outcome = Literal["ok", "failed", "refused", "dry run"]
CommitState = Literal["committed", "not committed", "no commit", "dry run"]


@dataclass(frozen=True)
class CommandResult:
    """What one attempted command did (spec §5 Preparation and execution; DEC-19, DEC-27)."""

    command: WriteCommand
    outcome: Outcome
    returncode: int | None = None  # None when it didn't run
    stdout: str = ""  # masked
    stderr: str = ""  # masked, all of it
    error: str | None = None  # masked short error
    commit: Commit | None = None
    pushed: bool | None = None
    state: CommitState | None = None
    stray: tuple[str, ...] = ()  # uncommitted paths after the command, or the refusal's
    reporting_error: str | None = None  # the command ran, then reading its result failed


@dataclass(frozen=True)
class WriteResult:
    """Every command result in execution order, and the commands left unrun (DEC-27)."""

    results: tuple[CommandResult, ...] = ()
    unrun: tuple[WriteCommand, ...] = ()
    refused: str | None = None  # why nothing ran
    warning: tuple[str, ...] = ()  # stray files with auto-commit off (DEC-8)
    dry_run: bool = False
    refresh: bool = False  # a command was attempted: the front end refreshes

    @property
    def ok(self) -> bool:
        return self.refused is None and all(r.outcome in ("ok", "dry run") for r in self.results)


# --- Result lines (spec §6 Drift *Result*, §8 Output; DEC-35) ----------------

VERBS: dict[Action, str] = {
    "apply": "applied",
    "re-add": "re-added",
    "forget": "forgot",
    "destroy": "destroyed",
    "chattr": "changed attributes of",
    "edit": "edited",
    "edit-source": "edited",
    "merge": "merged",
    "add": "added",
    "edit-special": "edited",
    "ignore": "ignored",
    "remove": "set to delete",
    "unignore": "took out",
}


_ACTION_NAMES: dict[Action, str] = {
    "edit-source": "edit",
    "edit-special": "edit",
    "remove": "delete on every machine",
    "unignore": "un-ignore",
}


def action_name(action: Action) -> str:
    """The action as a message words it."""
    return _ACTION_NAMES.get(action, action)


def targets_text(targets: Sequence[Path]) -> str:
    """The one target in `~` form, or `N targets`."""
    return display_target(targets[0]) if len(targets) == 1 else f"{len(targets)} targets"


def outcome_line(
    action: Action,
    targets: Sequence[Path],
    *,
    dry_run: bool,
    commit: Commit | None,
    pushed: bool | None,
    state: CommitState | None,
    name: str = "",
) -> str:
    """A command that ran, or would have: committed, no commit, or dry run.

    The lines `cheztui edit` and `add` print and the TUI's log line shows,
    from this one function, so the two can't word a commit differently (DEC-35).
    """
    name = name or targets_text(targets)
    if dry_run:
        return f"would {action_name(action)} {name} (dry run)"
    if commit is not None:
        push = "pushed" if pushed else "not pushed"
        return f'{VERBS[action]} {name} → {commit.sha[:7]} "{commit.subject}" ({push})'
    return f"{VERBS[action]} {name} ({state})"


STOPPED_FIRST = "stopped before the write started; nothing was written"


def _committed(commit: Commit, pushed: bool | None) -> str:
    return f"chezmoi had committed {commit.sha[:7]} ({'pushed' if pushed else 'not pushed'})"


def _source_left(result: CommandResult) -> str:
    """What a failed or stopped command left in the source tree."""
    if result.reporting_error is not None:
        return "the source tree may have uncommitted changes"
    if result.commit is not None:
        return _committed(result.commit, result.pushed)
    if result.stray:
        return f"the source tree has uncommitted changes ({some(result.stray)})"
    return "the source tree has no uncommitted changes"


def _decrypted_copies(pf: Preflight) -> set[Path]:
    """chezmoi's temporary directories that hold decrypted contents now. They are in
    its `tempDir`, or for gpg always in `$TMPDIR`."""
    found = set()
    ours = Path(os.environ.get("TMPDIR") or "/tmp")
    for parent in {ours, pf.temp_dir or ours}:
        for own in parent.glob("chezmoi-encrypt*"):
            for folder, _, names in os.walk(own):
                for name in names:
                    with contextlib.suppress(OSError):
                        if (
                            not name.startswith("ciphertext")
                            and (Path(folder) / name).stat().st_size
                        ):
                            found.add(own)
    return found


def half_done(result: CommandResult) -> str:
    """What a write stopped by a second Ctrl-C may have left half done (DEC-55)."""
    name = targets_text(result.command.targets)
    return (
        f"stopped part-way: {_source_left(result)}, and {name} may not match its source; "
        "check both with chezmoi status and chezmoi git status"
    )


# What git and ssh print when they had to ask for something and couldn't.
_UNSIGNED = re.compile(r"failed to sign|failed to write commit object|incorrect passphrase")
_NO_LOGIN = re.compile(r"could not read (Username|Password)|Permission denied \(")


def _no_terminal(stderr: str) -> str | None:
    """Why git failed, when it may have needed a passphrase: a write that a command
    line guards has no terminal to type one in (DEC-55)."""
    if _UNSIGNED.search(stderr):
        return (
            "git couldn't sign the commit; if the signing key needs a passphrase, unlock it "
            "in its agent first, since cheztui can't ask for it"
        )
    if _NO_LOGIN.search(stderr):
        return (
            "git couldn't log in to push; if that needs a passphrase or a password, store it "
            "in an agent or a credential helper first, since cheztui can't ask for it"
        )
    return None


def failed(result: CommandResult) -> bool:
    return result.outcome in ("failed", "refused") or result.reporting_error is not None


def command_line(result: CommandResult) -> str:
    """One command result's line (spec §6 *Result*'s table)."""
    command = result.command
    name = command.name
    verb = action_name(command.action)
    if result.outcome == "failed":
        return f"✗ {verb} {name} failed: {result.error}"
    if result.outcome == "refused":
        return f"✗ {verb} {name} refused: {result.error}"
    if result.reporting_error is not None:
        return f"✗ {verb} {name} ran, but reading the result failed: {result.reporting_error}"
    return outcome_line(
        command.action,
        command.targets,
        dry_run=result.outcome == "dry run",
        commit=result.commit,
        pushed=result.pushed,
        state=result.state,
        name=name,
    )


@dataclass(frozen=True)
class ResultReport:
    """A `WriteResult` as the TUI shows it (spec §6 *Result*)."""

    line: str  # the log line; each failed part carries its own `✗`
    failed: bool  # the log line takes the error colour
    entries: tuple[tuple[str, str | None], ...]  # session-log entries: text and diagnostic


def report(result: WriteResult) -> ResultReport:
    """One entry per command result in order, a failed one with its whole masked
    stderr, a refused one with its stray paths; then `not run:` per unrun command.
    The log line joins the results' lines, or is `✗ <refused>` when nothing ran."""
    entries: list[tuple[str, str | None]] = []
    for r in result.results:
        diagnostic = None
        if r.outcome == "failed":
            diagnostic = r.stderr.rstrip("\n") or r.error  # DEC-36
        elif r.outcome == "refused" and r.stray:
            diagnostic = "\n".join(r.stray)
        entries.append((command_line(r), diagnostic))
    if not result.results:
        entries.append((f"✗ {result.refused}", None))
    entries += [(f"not run: {action_name(c.action)} {c.name}", None) for c in result.unrun]
    if not result.results:
        return ResultReport(f"✗ {result.refused}", True, tuple(entries))
    line = "; ".join(command_line(r) for r in result.results)
    return ResultReport(line, any(failed(r) for r in result.results), tuple(entries))


def left_out_line(entry: WriteEntry) -> str:
    """An excluded entry of an interactive plan, for the session log (spec §6)."""
    name = action_name(entry.action)
    return f"left out of {name}: {entry.name} ({entry.excluded})"


def _whole_masker() -> Masker:
    # Whole masking needs no destination: the globs never decide it.
    return Masker(SecretsConfig(), Path("/"))


def mask_diagnostic(masker: Masker | None, text: str, *, whole: bool) -> str:
    """Mask command output that can't be assigned to one target (spec §5 Diagnostics, DEC-30).

    Without a masker the masking metadata is unknown, so the text is masked whole.
    """
    if masker is None:
        masker, whole = _whole_masker(), True
    return masker.mask(text, Path("/"), whole=whole, never_mask=False).text


def short_error(stderr: str, action: str, returncode: int) -> str:
    """The original last stderr line, or `chezmoi <action> exited <code>` (spec §5)."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    return lines[-1].strip() if lines else f"chezmoi {action} exited {returncode}"


def failure_message(error: ChezmoiError | GitError) -> str:
    """A failed read's one-line message (spec §4 Log line, §7).

    The CLI prints it after `cheztui: `, the TUI's log line after `✗ `. A
    failed command's message ends with its last stderr line.
    """
    if isinstance(error, ChezmoiFailed):
        tool, last = "chezmoi", error.last_line
    elif isinstance(error, GitFailed):
        lines = [line for line in error.stderr.splitlines() if line.strip()]
        tool, last = "git", lines[-1].strip() if lines else ""
    else:
        return str(error)
    return f"{tool} exited {error.returncode}" + (f": {last}" if last else "")


async def sanitized(awaitable: Awaitable[_T], masker: Masker | None, *, whole: bool) -> _T:
    """Await a read; a chezmoi or git failure re-raises with its stderr masked (DEC-30).

    The raise happens outside the handler, so the error keeps no reference
    to the unmasked one.
    """
    try:
        return await awaitable
    except (ChezmoiFailed, GitFailed) as e:
        error = type(e)(e.argv, e.returncode, mask_diagnostic(masker, e.stderr, whole=whole))
    raise error


@dataclass(frozen=True)
class _Edit:
    """A scripted edit ready to run: `expected` is the sha256 of the source after it."""

    result: ScriptResult
    preflight: Preflight
    entry: WriteEntry
    source: Path
    expected: str


@dataclass(frozen=True)
class Refusal:
    message: str
    stray: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScriptResult:
    """Scripted edit/add output, with masked diff and diagnostics (spec §8)."""

    target: Path
    source: Path | None
    template: bool
    encrypted: bool
    diff: str = ""
    skipped: bool = False
    skip_text: str | None = None
    dry_run: bool = False
    commit: Commit | None = None
    pushed: bool | None = None
    verified: bool | None = None
    state: CommitState | None = None
    warning: tuple[str, ...] = ()
    stderr: str = ""
    error: str | None = None


def normalize_target(target: str | Path) -> Path:
    """Absolute with ~ expanded, without following symlinks (spec §8)."""
    return Path(os.path.abspath(Path(target).expanduser()))  # noqa: PTH100 (keep symlinks)


def display_target(target: Path) -> str:
    home = Path.home()
    if target.is_relative_to(home):
        return "~" if target == home else f"~/{target.relative_to(home)}"
    return str(target)


def _prepares(
    method: Callable[Concatenate[WriteOps, _P], Awaitable[_T]],
) -> Callable[Concatenate[WriteOps, _P], Coroutine[Any, Any, _T]]:
    """A preparation, started over from its pre-flight when a command in it had to
    wait for chezmoi's lock: a dry run on an older one could commit an edit made
    during the wait (spec §5 Pre-flight, §10)."""

    @functools.wraps(method)
    async def started_over(self: WriteOps, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        return await self.chezmoi.afresh(lambda cz: method(self.running(cz), *args, **kwargs))

    return started_over


class WriteOps:
    """The one write path (DEC-8): pre-flight, prepare, execute.

    One instance per front end: its lock serializes cheztui's own writes and
    previews (DEC-27). It doesn't lock out another process.
    """

    def __init__(
        self,
        chezmoi: Chezmoi,
        config: Config,
        *,
        git_runner: Runner | None = None,
        guard: Guard | None = None,
    ) -> None:
        self.chezmoi = chezmoi
        self.config = config
        self._git_runner = git_runner if git_runner is not None else run_subprocess
        self._guard = guard  # a command line's, for Ctrl-C during a write (DEC-55)
        self._lock = asyncio.Lock()

    def running(self, chezmoi: Chezmoi) -> WriteOps:
        """The same write path, its lock included, over another `Chezmoi`."""
        ops = copy.copy(self)
        ops.chezmoi = chezmoi
        return ops

    def git(self, preflight: Preflight) -> Git:
        """Git in chezmoi's effective working tree (spec §10, DEC-23)."""
        return Git(self._git_runner, work_tree=preflight.working_tree)

    def masker(self, preflight: Preflight) -> Masker:
        # `~` in the globs is chezmoi's destination (DEC-26).
        return Masker(self.config.secrets, preflight.dest_dir)

    async def preflight(self) -> Preflight:
        """Read effective config and porcelain status (spec §5 Pre-flight; DEC-8, DEC-23).

        Failures raise, their output masked whole since no target is known
        yet (DEC-30); they never read as a clean tree.
        """
        config = await sanitized(self.chezmoi.dump_config(), None, whole=True)
        git = Git(self._git_runner, work_tree=config.working_tree)
        stray = await sanitized(git.porcelain(), None, whole=True)
        return Preflight(
            source_dir=config.source_dir,
            dest_dir=config.dest_dir,
            working_tree=config.working_tree,
            auto_commit=config.auto_commit,
            stray=tuple(stray),
            edit_command=config.edit_command,
            edit_args=config.edit_args,
            auto_push=config.auto_push,
            temp_dir=config.temp_dir,
        )

    # --- Scripted edit (spec §8; DEC-11, DEC-18, DEC-31) -------------------

    async def edit(
        self,
        target: str | Path,
        spec: Spec,
        *,
        dry_run: bool = False,
        allow_drift: bool = False,
        reveal: bool = False,
    ) -> ScriptResult | Refusal:
        target = normalize_target(target)
        planned = await self._plan_edit(target, spec, dry_run, allow_drift, reveal)
        if not isinstance(planned, _Edit):
            return planned
        with self._guarded():
            write = self._write_edit(target, spec, planned, allow_drift)
            return await self._naming_copies(planned.preflight, write)

    async def _write_edit(
        self, target: Path, spec: Spec, planned: _Edit, allow_drift: bool
    ) -> ScriptResult | Refusal:
        # execute takes the same lock and rechecks pre-flight (DEC-27).
        with tempfile.TemporaryDirectory(prefix="cheztui-edit-", ignore_cleanup_errors=True) as own:
            handover, opened = Path(own) / "spec.json", Path(own) / "opened.json"
            payload: dict[str, Any] = {"spec": spec.raw, "sha256": planned.expected}
            if planned.result.encrypted:
                payload["opened"] = str(opened)
            handover.touch(0o600)
            handover.write_text(json.dumps(payload), encoding="utf-8")
            # -P keeps the working directory off sys.path (§8 step 7, DEC-18).
            editor = shlex.join([sys.executable, "-P", "-m", "cheztui", "_editor"])
            args = (
                "edit",
                "--apply",
                "--hardlink=false",
                *(("--force",) if allow_drift else ()),
                str(target),
            )
            prefix = tuple(self.chezmoi.argv())
            command = WriteCommand(
                "edit",
                (target,),
                (*prefix, *args),
                False,
                (("EDITOR", editor), ("VISUAL", editor), ("CHEZTUI_EDIT_SPEC", str(handover))),
                refuse_drift=not allow_drift,
            )
            plan = WritePlan(planned.preflight, (planned.entry,), (command,), prefix=prefix)
            outcome = await self.execute(plan, confirmed=True)
            if planned.result.encrypted:
                empty_copy(opened, planned.source)
        result_or_refusal = self._script_result(
            planned.result, outcome, auto_commit=planned.preflight.auto_commit
        )
        if isinstance(result_or_refusal, Refusal) or result_or_refusal.error is not None:
            return result_or_refusal
        return await self._checked_after(
            result_or_refusal, self._verify_edit(result_or_refusal, planned)
        )

    async def _verify_edit(self, result: ScriptResult, planned: _Edit) -> ScriptResult:
        actual, verified = await asyncio.gather(
            self._edit_bytes(planned.source, result.encrypted), self.chezmoi.verify(result.target)
        )
        verified = verified and hashlib.sha256(actual).hexdigest() == planned.expected
        name = display_target(result.target)
        return replace(
            result,
            verified=verified,
            error=None if verified else f"{name} doesn't verify after the edit",
        )

    @_prepares
    async def _plan_edit(
        self, target: Path, spec: Spec, dry_run: bool, allow_drift: bool, reveal: bool
    ) -> _Edit | ScriptResult | Refusal:
        """What there is to run, or the outcome when there is nothing."""
        name = display_target(target)
        async with self._lock:
            managed = await self._managed_at(target)
            entry = next((e for e in managed.values() if e.absolute == target), None)
            if entry is None:
                return Refusal(f"{name} isn't managed by chezmoi; use cheztui add to add it")
            files, encrypted, externals, templates = await asyncio.gather(
                *(
                    sanitized(self.chezmoi.managed([kind], [target]), None, whole=True)
                    for kind in ("files", "encrypted", "externals")
                ),
                sanitized(self.chezmoi.templates([target]), None, whole=True),
            )
            if any(e.absolute == target for e in externals.values()):
                return Refusal(f"{name} is an external; edit its .chezmoiexternal entry instead")
            if not any(e.absolute == target for e in files.values()):
                return Refusal(f"{name} isn't a regular file; cheztui edit edits one file's text")
            is_template = any(e.absolute == target for e in templates.values())
            is_encrypted = any(e.absolute == target for e in encrypted.values())
            drifted = await self._drifted(target)
            if drifted and not allow_drift:
                return Refusal(drifted)
            # A git failure raises: cheztui couldn't look, it didn't refuse (DEC-41).
            pf = await self.preflight()
            if pf.edit_command:
                return Refusal(
                    f"chezmoi's edit.command is set ({pf.edit_command}), so chezmoi won't run "
                    "cheztui's editor; unset it to use cheztui edit"
                )
            if pf.blocked:
                return Refusal("the source tree has uncommitted changes", pf.stray)
            source = entry.source_absolute
            if source is None:
                return Refusal(f"{name} has no source file")
            raw = await self._edit_bytes(source, is_encrypted)
            try:
                original = raw.decode("utf-8")
            except UnicodeError:
                return Refusal(f"{name} isn't UTF-8 text")
            try:
                new = apply_spec(spec, original, name)
            except SpecError as e:
                return Refusal(str(e))
            result = ScriptResult(
                target,
                source,
                is_template,
                is_encrypted,
                skipped=new is None,
                skip_text=spec.skip_if_contains,
                dry_run=dry_run or self.chezmoi.dry_run,
                warning=pf.stray if pf.warns else (),
            )
            if new is None:
                return result
            masker = self.masker(pf)
            diff = unified_diff(original, new, str(target.relative_to(pf.dest_dir)))
            whole = is_encrypted or masker.masks_whole(target)
            diff = (
                masker.mask(diff, target, diff=True, whole=True).text
                if whole and not reveal
                else diff
            )
            result = replace(result, diff=diff)
            if result.dry_run:
                return result
            tags = tuple(t for t, yes in (("tmpl", is_template), ("enc", is_encrypted)) if yes)
            write_entry = await self._masking(
                WriteEntry(target, source, "edit", True), tags, masker
            )
            return _Edit(result, pf, write_entry, source, sha256(new))

    async def _drifted(self, target: Path) -> str | None:
        """Why a scripted edit without --allow-drift can't take `target`, or None."""
        status = await sanitized(self.chezmoi.status([target]), None, whole=True)
        if not status:
            return None
        return (
            f"{display_target(target)} has drifted ({status[0].columns}); applying would "
            "overwrite it. Resolve it first, or pass --allow-drift"
        )

    async def _managed_at(self, target: Path) -> dict[str, ManagedEntry]:
        """chezmoi's managed entries at `target`, none when it is outside the destination.

        managed rejects an outside-destination argument; only that rejection
        reads as not managed, decided by the effective destination. Inside it,
        the failure propagates (§8 step 1, DEC-32).
        """
        try:
            return await sanitized(self.chezmoi.managed(targets=[target]), None, whole=True)
        except ChezmoiFailed:
            cfg = await sanitized(self.chezmoi.dump_config(), None, whole=True)
            if target.is_relative_to(cfg.dest_dir):
                raise
            return {}

    async def _edit_bytes(self, source: Path, encrypted: bool) -> bytes:
        return await sanitized(
            self.chezmoi.decrypt(source) if encrypted else self.chezmoi.source_bytes(source),
            None,
            whole=True,
        )

    def _guarded(self) -> contextlib.AbstractContextManager[None]:
        return self._guard.protecting() if self._guard is not None else contextlib.nullcontext()

    @property
    def _stopped(self) -> bool:
        """Whether a second Ctrl-C stopped the write (DEC-55)."""
        return self._guard is not None and self._guard.stopped

    async def _naming_copies(
        self, pf: Preflight, write: Coroutine[Any, Any, ScriptResult | Refusal]
    ) -> ScriptResult | Refusal:
        """`write`, its error naming the decrypted copies that a stop left behind.

        Those `empty_copy` can't reach: chezmoi was killed before the editor ran, or
        while gpg worked on a copy of its own.
        """
        before = _decrypted_copies(pf)
        result = await write
        if isinstance(result, Refusal) or result.error is None or not self._stopped:
            return result
        left = sorted(_decrypted_copies(pf) - before)
        if not left:
            return result
        names = some([str(path) for path in left])
        note = f"decrypted contents may be left in {names}; delete what is there"
        return replace(result, error=f"{result.error}; {note}")

    async def _checked_after(
        self, result: ScriptResult, check: Coroutine[Any, Any, ScriptResult]
    ) -> ScriptResult:
        """`check`, which verifies a finished write, unless a second Ctrl-C ends it.

        Its failure is the result's error, never raised: a failed read means that
        nothing was written (spec §7), and here the write went through (§8).
        """
        name = display_target(result.target)
        try:
            return await (check if self._guard is None else self._guard.stoppable(check))
        except Stopped:
            error = f"stopped before {name} was verified; the write itself had finished"
        except ChezmoiError as e:
            error = f"the write finished, but {name} couldn't be verified: {failure_message(e)}"
        if result.commit is not None:
            error += f"; {_committed(result.commit, result.pushed)}"
        elif result.state == "not committed":
            error += "; the change isn't committed"
        return replace(result, verified=False, error=error)

    def _script_result(
        self, result: ScriptResult, outcome: WriteResult, *, auto_commit: bool
    ) -> ScriptResult | Refusal:
        if outcome.refused:
            return Refusal(outcome.refused)
        (done,) = outcome.results
        if done.outcome == "refused":
            if self._stopped:  # a check it ended, whose own error would mislead
                return Refusal(STOPPED_FIRST)
            return Refusal(done.error or "write refused", done.stray)
        error = done.error
        if done.outcome == "failed" and self._stopped:
            error = half_done(done)
        elif done.reporting_error is not None:
            error = f"the command ran but reporting failed: {done.reporting_error}"
        elif error is not None and (done.commit is not None or (auto_commit and done.stray)):
            error += f"; {_source_left(done)}"
        return replace(
            result,
            commit=done.commit,
            pushed=done.pushed,
            state=done.state,
            warning=outcome.warning or result.warning,
            stderr=done.stderr,
            error=error,
            verified=False if error is not None else None,
        )

    # --- Add new files (spec §8 New files; DEC-19, DEC-31) ----------------

    async def add(
        self,
        target: str | Path,
        *,
        template: bool = False,
        encrypt: bool = False,
        dry_run: bool = False,
        reveal: bool = False,
    ) -> ScriptResult | Refusal:
        target = normalize_target(target)
        planned = await self._plan_add(target, template, encrypt, dry_run, reveal)
        if isinstance(planned, (ScriptResult, Refusal)):
            return planned
        result, plan = planned
        with self._guarded():
            return await self._naming_copies(plan.preflight, self._write_add(result, plan))

    async def _write_add(self, result: ScriptResult, plan: WritePlan) -> ScriptResult | Refusal:
        outcome = await self.execute(plan, confirmed=True)
        result_or_refusal = self._script_result(
            result, outcome, auto_commit=plan.preflight.auto_commit
        )
        if isinstance(result_or_refusal, Refusal) or result_or_refusal.error is not None:
            return result_or_refusal
        return await self._checked_after(result_or_refusal, self._verify_add(result_or_refusal))

    async def _verify_add(self, result: ScriptResult) -> ScriptResult:
        target = result.target
        managed = await sanitized(self.chezmoi.managed(targets=[target]), None, whole=True)
        entry_after = next((e for e in managed.values() if e.absolute == target), None)
        if entry_after is None:
            return replace(result, verified=False, error="chezmoi added nothing")
        verified = await self.chezmoi.verify(target)
        return replace(
            result,
            source=entry_after.source_absolute,
            verified=verified,
            error=None if verified else f"{display_target(target)} doesn't verify after the add",
        )

    @_prepares
    async def _plan_add(
        self, target: Path, template: bool, encrypt: bool, dry_run: bool, reveal: bool
    ) -> tuple[ScriptResult, WritePlan] | ScriptResult | Refusal:
        """What there is to run, or the outcome when there is nothing."""
        name = display_target(target)
        async with self._lock:
            # Outside the destination, the add dry run gives the refusal (§8, DEC-32).
            managed = await self._managed_at(target)
            removed = await sanitized(removed_targets(self.chezmoi), None, whole=True)
            if target in removed or _inside(target, removed) is not None:
                return Refusal(_deleted_by_a_rule(target, removed))
            if managed:
                if any(
                    e.absolute != target and e.absolute.is_relative_to(target)
                    for e in managed.values()
                ):
                    return Refusal(f"{name} contains managed entries; use cheztui edit on them")
                return Refusal(f"{name} is already managed; use cheztui edit")
            # A git failure raises: cheztui couldn't look, it didn't refuse (DEC-41).
            pf = await self.preflight()
            if pf.blocked:
                return Refusal("the source tree has uncommitted changes", pf.stray)
            through = _through_a_symlink(target, pf.dest_dir)
            if through is not None:
                return Refusal(f"{name} is {through}")
            masker = self.masker(pf)
            chosen: set[AddFlag] = set()
            chosen |= {"template"} if template else set()
            chosen |= {"encrypt"} if encrypt else set()
            flags = _add_arguments(chosen)
            masking, _ = await self._add_masking(target, chosen, masker)
            whole = bool(masking)
            done = await self._add_dry_run(target, flags)
            if done.returncode or not done.stdout:
                stderr = _decode(done.stderr)
                error = (
                    short_error(stderr, "add", done.returncode)
                    if done.returncode
                    else (
                        "chezmoi would add nothing to the source"
                        + (f": {short_error(stderr, 'add', 0)}" if stderr.strip() else "")
                    )
                )
                return Refusal(mask_diagnostic(masker, error, whole=whole))
            diff = _decode(done.stdout)
            if whole and not reveal:
                diff = masker.mask(diff, target, diff=True, whole=True).text
            result = ScriptResult(
                target,
                None,
                template,
                encrypt,
                diff=diff,
                dry_run=dry_run or self.chezmoi.dry_run,
                warning=pf.stray if pf.warns else (),
            )
            if result.dry_run:
                return result
            prefix = tuple(self.chezmoi.argv())
            command = WriteCommand("add", (target,), (*prefix, "add", *flags, str(target)), False)
            # Directory diagnostics cover every added file, so inherit whole masking (§5).
            entry = WriteEntry(
                target,
                None,
                "add",
                True,
                masking=masking,
            )
            return result, WritePlan(pf, (entry,), (command,), prefix=prefix)

    # --- What adding shares: `cheztui add` and Adopt's `a` (spec §6 Adopt, §8) ---

    async def _add_dry_run(self, target: Path, flags: tuple[str, ...]) -> Completed:
        """What `chezmoi add` would do. Unmasked: transient (DEC-30)."""
        args = _arguments("add", "", (*PREVIEW_FLAGS, *flags))
        return await self.chezmoi.run(*args, str(target), check=False)

    async def _add_masking(
        self, target: Path, flags: Collection[AddFlag], masker: Masker
    ) -> tuple[tuple[str, ...], list[Path]]:
        """Why the addition is masked whole, and the `always_mask` files behind it."""
        found = await asyncio.to_thread(_always_masked, target, masker, "follow" in flags)
        if "encrypt" in flags:
            return ("encrypted",), found
        return ("always_mask",) if found else (), found

    async def _cant_adopt(self, command: WriteCommand, pf: Preflight) -> str | None:
        """Why what the command names can't be added, ignored or removed now, or None.

        Asked again just before it runs: `chezmoi add` overwrites the source of
        an entry that has become managed, writes half of one reached through a
        symlink, and `--exact` can make an unmanaged parent exact (DEC-52) or
        take in a file chezmoi then fails on (spec §6 *Add*, *Add's flags*).
        """
        managed = await self.chezmoi.managed(targets=command.targets)
        now = sorted(
            m.absolute
            for m in managed.values()
            if any(m.absolute.is_relative_to(t) for t in command.targets)
        )
        if now:
            return f"chezmoi manages {some([display_target(t) for t in now])} now"
        if command.action != "ignore":
            # Adding what is in a removed directory leaves chezmoi stuck (DEC-53).
            removed = await removed_targets(self.chezmoi)
            for target in command.targets:
                if _inside(target, removed) is not None:
                    return _deleted_by_a_rule(target, removed)
        kinds = command.rules.kinds if command.rules is not None else ()
        for target, kind in zip(command.targets, kinds, strict=bool(kinds)):
            # The rule would delete something else than what was previewed.
            now_is = unmanaged_kind(target)
            if command.action == "remove" and now_is != kind:
                changed = "is gone" if now_is is None else "changed after the preview"
                return f"{display_target(target)} {changed}"
        if command.action == "ignore":
            return None
        for target in command.targets:
            through = _through_a_symlink(target, pf.dest_dir)
            if through is not None:
                return f"{display_target(target)} is {through}"
        if "--exact" in command.argv[len(self.chezmoi.argv()) :]:
            own = await self._with_a_source()
            for target in command.targets:
                if not _parent_managed(target, own, pf):
                    return f"chezmoi doesn't manage {display_target(target.parent)} now"
                reason = await self._cant_be_exact(target, pf)
                if reason is not None:
                    return f"{display_target(target)} {reason}"
        return None

    async def _cant_be_exact(
        self, directory: Path, pf: Preflight, *, managed: bool = False
    ) -> str | None:
        """What in a directory would make every later `chezmoi status` and `apply`
        fail if it were exact, or None (spec §6 *Attributes*, *Add's flags*).

        Adding makes the directories inside exact too; `chattr` on a managed one
        doesn't, so there only what is directly in it counts.
        """
        try:
            found = await asyncio.to_thread(_special_files, directory, deep=not managed)
        except OSError as e:
            if managed and isinstance(e, FileNotFoundError):
                return None  # the next apply makes it
            return f"can't take exact: can't check what is in it: {e.strerror}"
        if not found:
            return None
        # `chezmoi unmanaged` never lists these, so only adding says which are ignored.
        # A managed directory isn't asked about whole: chezmoi would prompt for its templates.
        said = "\n"
        for path in found if managed else [directory]:
            done = await self._add_dry_run(path, ())
            if done.returncode == 0:
                said += _decode(done.stderr)

        def ignored(path: Path) -> bool:
            above = [p for p in (path, *path.parents) if p.is_relative_to(directory)]
            return any(f"\n{_IGNORING}{p.relative_to(pf.dest_dir)}\n" in said for p in above)

        names = [_one_line(str(p.relative_to(directory))) for p in found if not ignored(p)]
        if not names:
            return None
        return f"can't take exact: it holds a pipe, a socket or a device: {some(sorted(names))}"

    async def _with_a_source(self) -> set[Path]:
        """The managed entries with a source of their own, so no directory that is
        there only for an external (DEC-47)."""
        managed = await self.chezmoi.managed(exclude=["externals"])
        return {m.absolute for m in managed.values() if m.source_relative}

    # --- Adopt (spec §6 Adopt; DEC-48, DEC-52) -----------------------------------

    @_prepares
    async def read_add(self, rows: Sequence[UnmanagedEntry]) -> AddChoice:
        """The flags every chosen entry can take, for the picker."""
        async with self._lock:
            pf = await self.preflight()
            entries = await self._unmanaged_entries("add", rows, pf)
            found = AddChoice(WritePlan(pf, entries, prefix=tuple(self.chezmoi.argv())))
            if pf.blocked or not found.taken:
                return found
            own = await sanitized(self._with_a_source(), None, whole=True)
            shared = set.intersection(*(_takes(t, own, pf) for t in found.taken))
            links = any(t.is_symlink() for t in found.taken)
            if links and "follow" not in shared:
                shared -= FILE_FLAGS  # a symlink takes them only along with `follow`
            if "exact" in shared:
                for target in found.taken:
                    if await sanitized(self._cant_be_exact(target, pf), None, whole=True):
                        shared.discard("exact")
                        break
            if "encrypt" in shared and not await self.chezmoi.encrypts():
                shared.discard("encrypt")
            offered = tuple(flag for flag in ADD_FLAGS if flag in shared)
            return replace(found, offered=offered, needs_follow=links)

    @_prepares
    async def prepare_add(
        self, rows: Sequence[UnmanagedEntry], flags: Collection[AddFlag] = ()
    ) -> WritePlan:
        """Add the entries in one command, all with the same flags.

        A directory takes everything in it, so what is chosen inside one isn't
        named. Each target is previewed on its own, with what chezmoi warns of.
        """
        async with self._lock:
            pf = await self.preflight()
            entries = await self._unmanaged_entries("add", rows, pf)
            arguments = _add_arguments(flags)
            prefix = tuple(self.chezmoi.argv())
            plan = WritePlan(pf, entries, prefix=prefix, flags=arguments)
            if pf.blocked:
                return replace(plan, commands=_commands(entries, prefix, flags=arguments))
            own = await sanitized(self._with_a_source(), None, whole=True)
            masker = self.masker(pf)
            ready = list(entries)
            for i, e in enumerate(entries):
                if e.excluded is not None or e.implied_by is not None:
                    continue
                unfit = set(flags) - _takes(e.target, own, pf)
                if unfit:
                    ready[i] = _left_out(e, f"it can't take {', '.join(sorted(unfit))}")
                    continue
                alone = FILE_FLAGS & {*flags} if "follow" not in flags else set()
                if alone and e.target.is_symlink():
                    why = f"a symlink takes {', '.join(sorted(alone))} only along with follow"
                    ready[i] = _left_out(e, why)
                    continue
                if "exact" in flags:
                    reason = await sanitized(self._cant_be_exact(e.target, pf), None, whole=True)
                    if reason is not None:
                        ready[i] = _left_out(e, reason)
                        continue
                masking, always = await self._add_masking(e.target, flags, masker)
                done = await self._add_dry_run(e.target, arguments)
                stderr = _decode(done.stderr)
                said = _add_warnings(stderr, e.target)
                # A failure's own error is always one more message of no known form.
                if said.secrets or said.unplaced > (done.returncode != 0):
                    masking = (*masking, "secret")
                whole = bool(masking)
                if done.returncode != 0:
                    error = short_error(stderr, "add", done.returncode)
                    return replace(
                        plan,
                        entries=tuple(ready),
                        error=masker.mask(error, e.target, whole=whole).text,
                        diagnostic=masker.mask(stderr, e.target, whole=whole).text,
                    )
                other = [mask_diagnostic(masker, line, whole=whole) for line in said.other]
                if not done.stdout:
                    why = f": {other[-1]}" if other else ""
                    ready[i] = _left_out(e, f"chezmoi would add nothing{why}")
                    continue
                clear = "encrypt" not in flags and ("follow" in flags or not e.target.is_symlink())
                warnings = await self._unencrypted(e.target, always) if clear else []
                found = [
                    # chezmoi's own words for the rule that matched, never the match.
                    f"chezmoi found a possible secret: {mask_diagnostic(masker, line, whole=False)}"
                    for line in said.secrets
                ]
                warnings += _few(found)
                if said.ignored:
                    warnings.append(f"leaves out what is ignored: {some(said.ignored)}")
                diff = masker.mask(_decode(done.stdout), e.target, diff=True, whole=whole).text
                ready[i] = replace(e, diff=diff, masking=masking, warnings=(*warnings, *other))
            left = {e.target for e in ready if e.excluded is not None}
            # What was chosen inside a directory that is left out goes with it.
            ready = [
                _left_out(e, f"goes with {display_target(e.implied_by)}, which is left out")
                if e.implied_by in left and e.implied_by is not None
                else e
                for e in ready
            ]
            return replace(
                plan,
                entries=tuple(ready),
                commands=_commands(ready, prefix, flags=arguments),
            )

    async def _unencrypted(self, target: Path, always: Sequence[Path]) -> list[str]:
        """The warning for the `always_mask` files that would be added in clear text."""
        # Masking covers an ignored file too; only what chezmoi adds is worth a
        # warning: neither the file nor a directory above it is ignored.
        way = {
            path: [path, *(p for p in path.parents if p != target and p.is_relative_to(target))]
            for path in always
            if path != target
        }
        asked = sorted({p for paths in way.values() for p in paths})
        kept = set(await sanitized(self.chezmoi.unmanaged(*asked), None, whole=True))
        names = [str(p.relative_to(target)) for p, paths in sorted(way.items()) if kept >= {*paths}]
        if target in always:
            names = []
        elif not names:
            return []
        what = f": {some(names)}" if names else ""
        return [f"added unencrypted, though always_mask covers it{what}"]

    async def _unmanaged_entries(
        self, action: Action, rows: Sequence[UnmanagedEntry], pf: Preflight
    ) -> tuple[WriteEntry, ...]:
        """The plan's entries, judged by what is on disk and in chezmoi now.

        What is chosen inside a chosen directory goes with it.
        """
        kinds = {t: unmanaged_kind(t) for t in sorted({r.target for r in rows}, key=str)}
        there = [t for t, kind in kinds.items() if kind is not None]
        managed: set[Path] = set()
        removed: frozenset[Path] = frozenset()
        listed = set(there)
        if there and not pf.blocked:
            found = await sanitized(self.chezmoi.managed(targets=there), None, whole=True)
            managed = {m.absolute for m in found.values()}
            removed = await sanitized(removed_targets(self.chezmoi), None, whole=True)
            listed = set(await sanitized(self.chezmoi.unmanaged(*there), None, whole=True))

        def reason(target: Path, kind: UnmanagedKind | None) -> str | None:
            if kind is None:
                return "it is gone"
            if target in removed or _inside(target, removed) is not None:
                return "a remove rule deletes it now"
            if target in managed:
                return "chezmoi manages it now"
            if any(m.is_relative_to(target) for m in managed):
                return "chezmoi manages something in it now"
            through = _through_a_symlink(target, pf.dest_dir) if action != "ignore" else None
            return (
                through
                or (_holds_the_source(target, pf) if action == "remove" else None)
                or eligibility(action, UnmanagedEntry(target, kind))
                or (None if target in listed else "chezmoi ignores it now")
            )

        entries = []
        dirs: set[Path] = set()
        for target, kind in kinds.items():
            excluded = reason(target, kind)
            under = next((p for p in reversed(target.parents) if p in dirs), None)
            if excluded is None and under is None and kind == "dir":
                dirs.add(target)
            entries.append(
                WriteEntry(
                    target,
                    None,
                    action,
                    selected=excluded is None,
                    excluded=excluded,
                    implied_by=under if excluded is None else None,
                )
            )
        return tuple(entries)

    async def prepare_ignore_unmanaged(self, rows: Sequence[UnmanagedEntry]) -> WritePlan:
        """Add an ignore rule for each entry, as `prepare_ignore` does (spec §5 *Rules*)."""
        return await self._prepare_unmanaged_rules("ignore", rows)

    async def prepare_remove(self, rows: Sequence[UnmanagedEntry]) -> WritePlan:
        """Add a remove rule for each entry: every machine deletes its copy on its
        next apply (spec §6 *Delete on every machine*; DEC-46, DEC-53)."""
        return await self._prepare_unmanaged_rules("remove", rows)

    @_prepares
    async def _prepare_unmanaged_rules(
        self, action: Literal["ignore", "remove"], rows: Sequence[UnmanagedEntry]
    ) -> WritePlan:
        async with self._lock:
            pf = await self.preflight()
            entries = list(await self._unmanaged_entries(action, rows, pf))
            plan = WritePlan(pf, tuple(entries), prefix=tuple(self.chezmoi.argv()))
            if pf.blocked:
                return plan
            lines, chosen, kinds = [], [], []
            for i, e in enumerate(entries):
                if e.excluded is not None or e.implied_by is not None:
                    continue
                kind = unmanaged_kind(e.target)
                if kind is None:
                    entries[i] = _left_out(e, "it is gone")
                    continue
                is_dir = kind == "dir"
                relative = e.target.relative_to(pf.dest_dir).as_posix()
                chosen.append(e.target)
                kinds.append(kind)
                lines.append(
                    remove_rule(relative)
                    if action == "remove"
                    else rule(relative, everything_in_it=is_dir)
                )
                if is_dir:
                    entries[i] = replace(e, warnings=(_everything_in(e.target),))
            return await self._plan_rules(plan, entries, chosen, lines, action, kinds)

    # --- Preparation (spec §5 Drift command plans; DEC-16, DEC-28) ---------

    async def prepare(self, action: Action, rows: Sequence[ActionRow]) -> WritePlan:
        """One action over the selected rows (or the current row), in Drift order.

        The two edits take exactly one row; every other action is one command.
        """
        rows = _deduplicated(rows)
        if action in ONE_TARGET and len(rows) > 1:
            raise ValueError("edit takes one target")
        return await self._prepare([(action, rows)])

    async def prepare_defaults(self, rows: Sequence[ActionRow]) -> WritePlan:
        """Each row's default fix, grouped apply, re-add, merge (spec §5, DEC-28).

        An entry in sync has none; it is listed under apply, left out (DEC-48).
        """
        rows = _deduplicated(rows)
        fixes: tuple[Fix, ...] = ("apply", "re-add", "merge")
        fix_of = {r.target: r.default_fix if isinstance(r, DriftRow) else "apply" for r in rows}
        groups = [(fix, [r for r in rows if fix_of[r.target] == fix]) for fix in fixes]
        return await self._prepare([(fix, group) for fix, group in groups if group])

    async def prepare_apply_all(self, rows: Sequence[DriftRow]) -> WritePlan:
        """Every row, ticking `src→` and `run` but no deletion (DEC-16; #15 is still open)."""
        rows = [r for r in _deduplicated(rows) if isinstance(r, DriftRow)]
        ticked = {r.target for r in rows if r.direction in ("src", "run") and not _deletes(r)}
        return await self._prepare([("apply", rows)], ticked=ticked)

    @_prepares
    async def _prepare(
        self,
        groups: Sequence[tuple[Action, Sequence[ActionRow]]],
        *,
        ticked: set[Path] | None = None,
    ) -> WritePlan:
        async with self._lock:
            # A fresh pre-flight before any writing dry run (DEC-8, DEC-27).
            pf = await self.preflight()
            tags = {r.target: r.tags for _, rows in groups for r in rows}
            entries: list[WriteEntry] = []
            for action, rows in groups:
                group = [_entry(action, row, ticked) for row in rows]
                if action == "destroy" and not pf.blocked:
                    group = await self._checked(group, pf)
                if action in ("forget", "destroy"):
                    group = await self._with_descendants(group, tags)
                entries += group
            prefix = tuple(self.chezmoi.argv())
            plan = WritePlan(
                pf,
                tuple(entries),
                _commands(entries, prefix),
                apply_all=ticked is not None,
                prefix=prefix,
            )
            if pf.blocked:
                return plan  # nothing that writes has run, dry runs included
            masker = self.masker(pf)
            masked = [await self._masking(e, tags.get(e.target, ()), masker) for e in entries]
            return await self._previews(replace(plan, entries=tuple(masked)), masker)

    # --- Destroy (spec §5 Destroy; DEC-44) ---------------------------------------

    async def _checked(self, entries: list[WriteEntry], pf: Preflight) -> list[WriteEntry]:
        """Leave out each entry destroying would take something unmanaged with, and
        warn of what goes with a directory's source that nothing else shows."""
        chosen = [e.target for e in entries if e.excluded is None]
        if not chosen:
            return entries
        reasons = await self._in_the_way(chosen, pf)
        sources = {
            m.source_absolute
            for m in (await sanitized(self.chezmoi.managed(), None, whole=True)).values()
            if m.source_relative
        }
        checked = []
        for e in entries:
            if e.target in reasons:
                e = replace(e, selected=False, excluded=reasons[e.target])
            elif e.excluded is None and e.source is not None:
                extra = [str(p.relative_to(e.source)) for p in _not_in(e.source, sources)]
                if extra:
                    # Ignored on this machine, or a special file: chezmoi's dry
                    # run shows neither.
                    e = replace(e, warnings=(f"also deletes from the source: {some(extra)}",))
            checked.append(e)
        return checked

    async def _in_the_way(self, targets: Sequence[Path], pf: Preflight) -> dict[Path, str]:
        """Why each target can't be destroyed: what is on disk now that chezmoi
        has no source for (spec §5 Destroy, DEC-44).

        `chezmoi destroy` deletes a target with everything in it, and its dry
        run says nothing of what it doesn't manage. An ignored file isn't in
        `managed`; a remove rule's target and an exact directory's extras are,
        as `remove`, so those are left out of what counts. So is a script: it
        has no file of its own, and destroying it deletes whatever is at its path.
        """
        managed, externals = await asyncio.gather(
            sanitized(
                self.chezmoi.managed(exclude=["externals", "scripts", "remove"]), None, whole=True
            ),
            sanitized(self.chezmoi.managed(["externals"]), None, whole=True),
        )
        own = {m.absolute for m in managed.values() if m.source_relative}
        external = {m.absolute for m in externals.values()}
        roots = {t for t in external if not any(p in external for p in t.parents)}
        reasons = {}
        for target in targets:
            through = _through_a_symlink(target, pf.dest_dir)
            if through is not None:
                reasons[target] = through
                continue
            if target not in own and os.path.lexists(target):
                reasons[target] = "chezmoi doesn't manage what is at its path"
                continue
            inside = sorted(r for r in roots if r.is_relative_to(target))
            around = {*inside, *(p for r in inside for p in r.parents)}
            try:
                extra = [p for p in _not_in(target, own) if p not in around]
            except OSError as e:
                reasons[target] = f"can't check what is in it: {e.strerror}"
                continue
            found = []
            if extra:
                names = some([str(p.relative_to(target)) for p in extra])
                found.append(f"holds what chezmoi doesn't manage: {names}")
            if inside:
                names = some([str(p.relative_to(target)) for p in inside])
                found.append(f"holds an external: {names}")
            if found:
                reasons[target] = "; ".join(found)
        return reasons

    # --- Attributes (spec §6 Files *Attributes*; DEC-15, DEC-49, DEC-50) ----

    @_prepares
    async def read_attributes(self, rows: Sequence[FileEntry]) -> Attributes:
        """The entries' current attributes, for the picker.

        chezmoi's own answer, never the source name (DEC-15): setting an
        attribute an entry has, or can't take, changes nothing, and only for
        the second does removing it change nothing too. The dry runs come
        after the pre-flight, one at a time: under auto-commit each runs git.
        """
        async with self._lock:
            pf = await self.preflight()
            entries, taken = await self._attribute_entries(_by_target(rows), pf)
            found = Attributes(WritePlan(pf, entries, prefix=tuple(self.chezmoi.argv())))
            if pf.blocked or not taken:
                return found
            offered = [
                a
                for a in KIND_ATTRIBUTES[taken[0].kind]
                if all(a in KIND_ATTRIBUTES[row.kind] for row in taken)
            ]
            files = [row for row in taken if row.kind == "file"]
            if {"create", "encrypted"} & {*offered} and await self._any_modify(files, pf):
                # `+create` would turn a `modify_` file into another type, and
                # chezmoi can't encrypt one.
                offered = [a for a in offered if a not in ("create", "encrypted")]
            state: list[tuple[Attribute, bool | None]] = []
            for attribute in offered:
                if attribute == "encrypted":
                    if await self._can_encrypt(taken[0]):
                        state.append((attribute, _all_or_none(["enc" in r.tags for r in taken])))
                    continue
                unset = await self._changed(f"+{attribute}", taken, pf)
                if attribute == "exact" and await self._cant_all_be_exact(sorted(unset), pf):
                    continue
                rest = [row for row in taken if row.target not in unset]
                if rest and len(await self._changed(f"-{attribute}", rest, pf)) < len(rest):
                    continue  # one of them can't take it
                state.append((attribute, _all_or_none([r.target not in unset for r in taken])))
            return replace(found, state=tuple(state))

    @_prepares
    async def prepare_attributes(
        self, rows: Sequence[FileEntry], changes: Mapping[Attribute, bool]
    ) -> WritePlan:
        """Set or unset `changes` on every entry that can take them, in one command.

        With no change asked for, chezmoi isn't run at all.
        """
        rows = _by_target(rows)
        modifiers = _modifiers(changes)
        async with self._lock:
            pf = await self.preflight()
            prefix = tuple(self.chezmoi.argv())
            if changes:
                entries, taken = await self._attribute_entries(rows, pf)
                if changes.get("exact") and not pf.blocked:
                    dirs = [row.target for row in taken if row.kind == "dir"]
                    unfit_dirs = await self._cant_all_be_exact(dirs, pf)
                    entries = tuple(
                        _left_out(e, unfit_dirs[e.target]) if e.target in unfit_dirs else e
                        for e in entries
                    )
                    taken = [row for row in taken if row.target not in unfit_dirs]
            else:
                entries = tuple(
                    replace(e, selected=False, excluded=e.excluded or "nothing to change")
                    for e in map(_attribute_entry, rows)
                )
                taken = []
            plan = WritePlan(
                pf,
                entries,
                _commands(entries, prefix, modifiers),
                prefix=prefix,
                modifiers=modifiers,
            )
            if pf.blocked or not plan.commands:
                return plan
            for row in taken:
                unfit = set(changes) - set(KIND_ATTRIBUTES[row.kind])
                if unfit:
                    raise ValueError(f"a {row.kind} can't take {', '.join(sorted(unfit))}")
            masker = self.masker(pf)
            warnings = await self._attribute_warnings(taken, changes, pf)
            tags = {row.target: row.tags for row in taken}
            masked = []
            for e in entries:
                e = await self._masking(e, tags.get(e.target, ()), masker)
                if "encrypted" in changes and e.excluded is None and "encrypted" not in e.masking:
                    # The dry run prints the contents that would be encrypted.
                    e = replace(e, masking=("encrypted", *e.masking))
                masked.append(replace(e, warnings=warnings.get(e.target, ())))
            return await self._previews(replace(plan, entries=tuple(masked)), masker)

    async def _attribute_entries(
        self, rows: Sequence[FileEntry], pf: Preflight
    ) -> tuple[tuple[WriteEntry, ...], list[FileEntry]]:
        """The plan's entries and the rows it takes.

        A template script is left out: whatever `chattr` changes on one, it
        also drops the `.tmpl` (DEC-50). It is found by that: unsetting
        `exact`, which no script has, changes its name.
        """
        entries = [_attribute_entry(row) for row in rows]
        scripts = [
            r
            for e, r in zip(entries, rows, strict=True)
            if e.excluded is None and r.kind == "script"
        ]
        if scripts and not pf.blocked:
            templates = await self._changed("-exact", scripts, pf)
            entries = [
                replace(e, selected=False, excluded=TEMPLATE_SCRIPT) if e.target in templates else e
                for e in entries
            ]
        taken = [r for e, r in zip(entries, rows, strict=True) if e.excluded is None]
        return tuple(entries), taken

    async def _cant_all_be_exact(self, dirs: Sequence[Path], pf: Preflight) -> dict[Path, str]:
        """The managed directories `exact` would break chezmoi on, each with why."""
        reasons = {}
        for target in dirs:
            reason = await sanitized(
                self._cant_be_exact(target, pf, managed=True), None, whole=True
            )
            if reason is not None:
                reasons[target] = reason
        return reasons

    async def _chattr(self, modifiers: str, rows: Sequence[FileEntry]) -> Completed:
        """One `chattr` dry run. Its output is transient: it can hold clear text."""
        args = _arguments("chattr", modifiers, PREVIEW_FLAGS)
        return await self.chezmoi.run(*args, *(str(row.target) for row in rows), check=False)

    async def _changed(self, modifier: str, rows: Sequence[FileEntry], pf: Preflight) -> set[Path]:
        """The entries a modifier other than `encrypted` would change.

        chezmoi prints a rename for each, naming its source in the working
        tree. Were a name to match no entry, each is asked about on its own.
        """
        done = await self._chattr(modifier, rows)
        if done.returncode != 0:
            stderr = mask_diagnostic(None, _decode(done.stderr), whole=True)
            raise ChezmoiFailed(done.argv, done.returncode, stderr)
        if not done.stdout:
            return set()
        if len(rows) == 1:
            return {rows[0].target}
        by_source = {
            os.path.relpath(row.source, pf.working_tree): row.target
            for row in rows
            if row.source is not None
        }
        start = "rename from "
        names = [
            line.removeprefix(start)
            for line in os.fsdecode(done.stdout).split("\n")
            if line.startswith(start)
        ]
        if names and all(name in by_source for name in names):
            return {by_source[name] for name in names}
        return {row.target for row in rows if await self._changed(modifier, [row], pf)}

    async def _any_modify(self, files: Sequence[FileEntry], pf: Preflight) -> bool:
        """Whether one is a `modify_` script, by the same two dry runs."""
        others = await self._changed("+modify", files, pf)
        rest = [row for row in files if row.target not in others]
        return bool(rest and await self._changed("-modify", rest, pf))

    async def _can_encrypt(self, row: FileEntry) -> bool:
        """Whether chezmoi has encryption configured: only the exit code is kept."""
        sign = "-" if "enc" in row.tags else "+"
        return (await self._chattr(f"{sign}encrypted", [row])).returncode == 0

    async def _attribute_warnings(
        self, rows: Sequence[FileEntry], changes: Mapping[Attribute, bool], pf: Preflight
    ) -> dict[Path, tuple[str, ...]]:
        """What the next apply would delete, and contents that become clear text."""
        warnings: dict[Path, list[str]] = {row.target: [] for row in rows}
        if changes.get("exact"):
            newly = await self._changed("+exact", rows, pf)
            for target in sorted(newly):
                if not _is_real_dir(target):
                    continue
                listed = await sanitized(self.chezmoi.unmanaged(target), None, whole=True)
                extra = [path.name for path in listed if path.parent == target]
                if extra:
                    warnings[target].append(f"the next apply deletes from it: {some(extra)}")
        if changes.get("empty") is False:
            newly = await self._changed("-empty", rows, pf)
            for target in sorted(newly):
                contents = await sanitized(self.chezmoi.cat(target), None, whole=True)
                # chezmoi counts a file of nothing but whitespace as empty.
                if not _decode(contents).strip():
                    warnings[target].append("empty: the next apply deletes it")
        if changes.get("encrypted") is False:
            for row in rows:
                if "enc" in row.tags:
                    warnings[row.target].append("puts its contents in the repo in clear text")
        return {target: tuple(lines) for target, lines in warnings.items()}

    async def _with_descendants(
        self, entries: list[WriteEntry], tags: dict[Path, tuple[str, ...]]
    ) -> list[WriteEntry]:
        """Add every managed descendant of a forgotten or destroyed directory (spec §5, DEC-28).

        They are previewed but not named in the command; a selected row
        under a forgotten directory becomes one of them. An external stays
        managed, so it is listed as left out, an archive or repo as one entry;
        what has a source of its own inside one is forgotten like any other
        descendant. A directory that only holds externals isn't forgotten
        either. Tags for added descendants come from chezmoi's metadata
        (DEC-15), into `tags`.
        """

        def is_dir(e: WriteEntry) -> bool:
            return e.excluded is None and "dir" in tags.get(e.target, ())

        if not any(map(is_dir, entries)):
            return entries
        managed, sourced, externals, templates, encrypted = await asyncio.gather(
            sanitized(self.chezmoi.managed(), None, whole=True),
            sanitized(self.chezmoi.managed(exclude=["externals"]), None, whole=True),
            sanitized(self.chezmoi.managed(["externals"]), None, whole=True),
            sanitized(self.chezmoi.templates(), None, whole=True),
            sanitized(self.chezmoi.managed(["encrypted"]), None, whole=True),
        )
        external = {m.absolute for m in externals.values()}
        # The external itself, never what an archive holds.
        roots = {t for t in external if not any(p in external for p in t.parents)}
        # A source directory can add entries inside an archive or repo.
        own = {m.absolute for m in sourced.values()}
        # In `managed` only because an external is below: no source to forget.
        above = {p for t in roots for p in t.parents}
        holders = {
            m.absolute
            for relative, m in managed.items()
            if relative not in sourced and m.absolute in above
        }
        entries = [
            replace(e, selected=False, excluded="no source") if e.target in holders else e
            for e in entries
        ]
        dirs = sorted((e.target for e in entries if is_dir(e)), key=lambda t: len(t.parts))
        if not dirs:
            return entries
        action = entries[0].action

        def parent(target: Path) -> Path | None:
            return next((d for d in dirs if target != d and target.is_relative_to(d)), None)

        def covered(target: Path) -> bool:
            """A holder, or an external's content: nothing to list on its own."""
            return target in holders or (
                target not in own and any(p in roots for p in target.parents)
            )

        rows = {e.target: e for e in entries}
        implied: dict[Path, list[WriteEntry]] = {d: [] for d in dirs}
        for m in sorted(managed.values(), key=lambda m: str(m.absolute)):
            under = parent(m.absolute)
            if under is None or covered(m.absolute):
                continue
            row = rows.get(m.absolute)
            tags.setdefault(
                m.absolute,
                tuple(
                    t for t, inc in (("tmpl", templates), ("enc", encrypted)) if m.relative in inc
                ),
            )
            left_out = "an external" if m.absolute in roots else None
            implied[under].append(
                WriteEntry(
                    target=m.absolute,
                    source=m.source_absolute if m.source_relative and not left_out else None,
                    action=action,
                    selected=left_out is None,
                    excluded=left_out,
                    implied_by=under,
                    direction=row.direction if row is not None else None,
                )
            )
        listed = {e.target for group in implied.values() for e in group}
        for e in entries:
            under = parent(e.target)
            if under is not None and e.target not in listed and not covered(e.target):
                implied[under].append(replace(e, selected=True, excluded=None, implied_by=under))
        result: list[WriteEntry] = []
        for e in entries:
            if parent(e.target) is None:
                result.append(e)
                result += sorted(implied.get(e.target, ()), key=lambda i: str(i.target))
        return result

    async def _masking(
        self, entry: WriteEntry, tags: tuple[str, ...], masker: Masker
    ) -> WriteEntry:
        """The entry's whole-masking reasons, as the Drift detail's (`masking_reasons`)."""
        if entry.excluded is not None:
            return entry
        reasons = await masking_reasons(self.chezmoi, masker, entry.target, entry.source, tags)
        return replace(entry, masking=reasons)

    async def _previews(self, plan: WritePlan, masker: Masker) -> WritePlan:
        """Dry-run each target on its own and mask it (spec §5 Drift command plans).

        The first failure blocks the plan with its masked error.
        """
        entries = list(plan.entries)
        for i, e in enumerate(entries):
            if e.excluded is not None or e.action in INTERACTIVE:
                continue
            args = (*_arguments(e.action, plan.modifiers, PREVIEW_FLAGS), str(e.target))
            done = await self.chezmoi.run(*args, check=False)
            whole, never_mask = _preview_rule(e, entries)
            rule = {"whole": whole, "never_mask": never_mask}
            if done.returncode != 0:
                stderr = _decode(done.stderr)
                error = short_error(stderr, e.action, done.returncode)
                return replace(
                    plan,
                    entries=tuple(entries),
                    error=masker.mask(error, e.target, **rule).text,
                    diagnostic=masker.mask(stderr, e.target, **rule).text,
                )
            diff = masker.mask(_decode(done.stdout), e.target, diff=True, **rule).text
            entries[i] = replace(e, diff=diff)
        return replace(plan, entries=tuple(entries))

    # --- Special files (spec §5 Special files; DEC-43, DEC-51) ---------------------

    async def prepare_special(self, file: SpecialFile) -> WritePlan:
        """Edit one special file in the editor `chezmoi edit` would open (DEC-4)."""
        async with self._lock:
            pf = (await self.preflight()).sparing(file.path)
            excluded = special_eligibility(file)
            entry = WriteEntry(
                file.path,
                file.path,
                "edit-special",
                selected=excluded is None,
                excluded=excluded,
                masking=("always_mask",) if self.masker(pf).masks_whole(file.path) else (),
            )
            argv = editor_argv(file.path, pf.edit_command, pf.edit_args, os.environ)
            command = WriteCommand("edit-special", (file.path,), argv, True)
            return WritePlan(
                pf,
                (entry,),
                () if excluded else (command,),
                prefix=tuple(self.chezmoi.argv()),
            )

    @_prepares
    async def prepare_ignore(self, rows: Sequence[FileEntry]) -> WritePlan:
        """Add an ignore rule for each entry (spec §5 *Rules*, §6 Files *Ignore*).

        One write of one file, so every entry's diff is the file's. A
        directory's rule takes everything in it, so what is chosen inside
        one gets no rule of its own.
        """
        rows = _by_target(rows)
        async with self._lock:
            pf = await self.preflight()
            entries = [_ignore_entry(row) for row in rows]
            plan = WritePlan(pf, tuple(entries), prefix=tuple(self.chezmoi.argv()))
            if pf.blocked:
                return plan
            managed = await sanitized(self.chezmoi.managed(), None, whole=True)
            targets = sorted(m.absolute for m in managed.values())
            inside = {row.target: [t for t in targets if row.target in t.parents] for row in rows}
            taken = {e.target for e in entries if e.excluded is None and e.target in targets}
            dirs = {r.target for r in rows if r.kind == "dir" or inside[r.target]} & taken
            lines, chosen = [], []
            for i, (e, row) in enumerate(zip(entries, rows, strict=True)):
                under = next((p for p in reversed(row.target.parents) if p in dirs), None)
                if row.target not in targets:
                    e = replace(e, selected=False, excluded="chezmoi doesn't manage it now")
                elif under is not None:
                    e = replace(e, selected=True, excluded=None, implied_by=under)
                elif e.excluded is None:
                    chosen.append(row.target)
                    lines.append(rule(row.relative, everything_in_it=row.target in dirs))
                    if inside[row.target]:
                        names = some([str(t.relative_to(row.target)) for t in inside[row.target]])
                        e = replace(e, warnings=(f"with everything in it: {names}",))
                entries[i] = e
            return await self._plan_rules(plan, entries, chosen, lines)

    async def _plan_rules(
        self,
        plan: WritePlan,
        entries: Sequence[WriteEntry],
        chosen: Sequence[Path],
        lines: Sequence[str],
        action: Literal["ignore", "remove"] = "ignore",
        kinds: Sequence[UnmanagedKind] = (),
    ) -> WritePlan:
        """The plan writing `lines`, one per `chosen` target, each entry showing the file's diff."""
        pf = plan.preflight
        root = await sanitized(self.chezmoi.source_path(), None, whole=True)
        file = rules_file(root, REMOVE if action == "remove" else IGNORE)
        masker = self.masker(pf)
        whole = masker.masks_whole(file)
        if whole:
            entries = [e if e.excluded else replace(e, masking=("always_mask",)) for e in entries]
        plan = replace(plan, entries=tuple(entries))
        if not lines:
            return plan
        try:
            old = _rules_file(file)
        except OSError as e:
            return replace(plan, error=f"can't use {file.name}: {e.strerror}")
        reason = await self._cant_add_to(file, old or b"", lines, masker)
        if reason is not None:
            left_out = (e if e.excluded else _left_out(e, reason) for e in entries)
            return replace(plan, entries=tuple(left_out))
        name = _in_tree(file, pf.working_tree)
        diff = unified_diff(_decode(old or b""), _decode(with_rules(old or b"", lines)), name)
        diff = masker.mask(diff, file, diff=True, whole=whole).text
        rules = Rules(file, _digest(old), tuple(lines), tuple(kinds))
        return replace(
            plan,
            entries=tuple(e if e.excluded else replace(e, diff=diff) for e in entries),
            commands=(WriteCommand(action, tuple(chosen), (), False, rules=rules),),
        )

    async def _cant_add_to(
        self, file: Path, old: bytes, lines: Sequence[str], masker: Masker
    ) -> str | None:
        """Why a rules file takes no rule: its template would join one to the line
        before it, here or where another branch renders (spec §5 *Rules*)."""
        probe = special.rules_probe(old, lines)
        try:
            rendered = await _render_rules(self.chezmoi, masker, file, probe)
        except ChezmoiError as e:
            whole = bool(_rules_masking(masker, file, old))
            why = mask_diagnostic(masker, failure_message(e), whole=whole)
            return f"{file.name} doesn't render now: {why}"
        if special.rules_survive(rendered, lines):
            return None
        return (
            f"the template in {file.name} would change a rule added at its end:"
            f" edit {file.name} in Files instead"
        )

    async def _add_rules(
        self, command: WriteCommand, rules: Rules, pf: Preflight, mask: Callable[[str], str]
    ) -> CommandResult:
        """Write the rules, check them, then commit. One chezmoi rejects, or that
        leaves its target managed, or still offered to add, takes them all back out.
        So does a remove rule that deletes anything but its target, or not that."""
        file = rules.file
        try:
            old = _rules_file(file)
        except OSError as e:
            return _refused(command, f"can't use {file.name}: {mask(e.strerror or str(e))}")
        if _digest(old) != rules.before:
            return _refused(command, f"{file.name} changed after the preview")
        if self.chezmoi.dry_run:
            return CommandResult(command, "dry run")
        try:
            removed = await self._removed() if command.action == "remove" else frozenset()
        except ChezmoiError as e:
            return _refused(command, f"pre-flight failed: {mask(str(e))}")

        async def check() -> _Stopped | None:
            if command.action == "remove":
                return await self._not_removed(command.targets, removed)
            effect = self._still_listed if rules.kinds else self._ineffective
            return await effect(command.targets)

        new = with_rules(old or b"", rules.lines)
        return await self._write_rules(command, file, old, new, check, pf, mask)

    async def _write_rules(
        self,
        command: WriteCommand,
        file: Path,
        old: bytes | None,
        new: bytes,
        check: Callable[[], Awaitable[_Stopped | None]],
        pf: Preflight,
        mask: Callable[[str], str],
    ) -> CommandResult:
        """Write a rules file, check it, then commit; put back as it was when the
        check says so, or can't tell."""
        failed = CommandResult(command, "failed")
        try:
            # chezmoi was asked something since `old` was read; nothing is from here on.
            if _rules_file(file) != old:
                return _refused(command, f"{file.name} changed after the preview")
        except OSError as e:
            return _refused(command, f"can't use {file.name}: {mask(e.strerror or str(e))}")
        try:
            file.write_bytes(new)
            stopped = await check()
        except (ChezmoiError, OSError) as e:
            stopped = _Stopped("can't change the rules", str(e), str(e))
        except BaseException:
            _put_back(file, old, new)
            raise
        if stopped is not None:
            return stopped.result(failed, mask, _put_back(file, old, new))
        if pf.auto_commit:
            stopped = await self._commit(file, pf)
            if stopped is not None:
                return stopped.result(failed, mask)
        return CommandResult(command, "ok", returncode=0)

    async def prepare_unignore(self, rules: Sequence[IgnoreRule]) -> WritePlan:
        """Take rules out of their files, one write and one commit for each file
        (spec §5 *Removing a rule*, §6 *Un-ignore*).

        Each is judged by what its file says now, taken out along with those
        before it: what is left must render to the same rules less that one.
        """
        rules = list({r.key: r for r in rules}.values())
        async with self._lock:
            pf = await self.preflight()
            entries = [
                WriteEntry(r.key, None, "unignore", selected=True, label=r.shown) for r in rules
            ]
            plan = WritePlan(pf, tuple(entries), prefix=tuple(self.chezmoi.argv()))
            if pf.blocked:
                return plan
            masker = self.masker(pf)
            commands = []
            for file in dict.fromkeys(r.file for r in rules):
                own = [i for i, r in enumerate(rules) if r.file == file]
                command = await self._plan_out(file, own, rules, entries, masker, pf)
                if command is not None:
                    commands.append(command)
            return replace(plan, entries=tuple(entries), commands=tuple(commands))

    async def _plan_out(
        self,
        file: SpecialFile,
        own: Sequence[int],
        rules: Sequence[IgnoreRule],
        entries: list[WriteEntry],
        masker: Masker,
        pf: Preflight,
    ) -> WriteCommand | None:
        """The command for one file's rules, `own` being their indexes; it fills in
        their entries."""

        def leave_out(indexes: Iterable[int], reason: str) -> None:
            for i in indexes:
                entries[i] = _left_out(entries[i], reason)

        edit = f"edit {file.relative} in Files instead"
        try:
            old = _rules_file(file.path) or b""
        except OSError as e:
            leave_out(own, f"can't use {file.relative}: {e.strerror}")
            return None
        masking = _rules_masking(masker, file.path, old)
        try:
            left = await self._read_rules(masker, file.path, old)
        except ChezmoiError as e:
            why = mask_diagnostic(masker, failure_message(e), whole=bool(masking))
            leave_out(own, f"{file.relative} doesn't render now: {why}")
            return None
        literal = rule_lines(os.fsdecode(old))
        lines: list[int] = []
        taken: list[int] = []
        for i in own:
            text = rules[i].text
            at = [n for n, said in literal if said == text]
            if text not in left:
                reason = "it isn't in effect now"
            elif left.count(text) > 1 or len(at) > 1:
                reason = f"{file.relative} has it more than once: {edit}"
            elif not at:
                reason = f"a template computes it: {edit}"
            else:
                less = [r for r in left if r != text]
                try:
                    new = without_lines(old, [*lines, *at])
                    same = await self._read_rules(masker, file.path, new) == less
                except ChezmoiError:
                    same = False
                if same and not special.can_lose(os.fsdecode(old), [*lines, *at]):
                    reason = (
                        "without its line, the template could change another rule"
                        f" on some machine: {edit}"
                    )
                elif same:
                    lines += at
                    taken.append(i)
                    left = less
                    continue
                else:
                    reason = f"taking its line out doesn't take out that rule alone: {edit}"
            leave_out([i], reason)
        if not taken:
            return None
        name = _in_tree(file.path, pf.working_tree)
        diff = unified_diff(_decode(old), _decode(without_lines(old, lines)), name)
        whole = masker.masks_whole(file.path)
        diff = masker.mask(diff, file.path, diff=True, whole=whole).text
        for i in taken:
            wins = rules[i].text.startswith("!")
            warnings = ("chezmoi may ignore more without it",) if wins else ()
            entries[i] = replace(entries[i], diff=diff, masking=masking, warnings=warnings)
        out = RulesOut(
            file.path,
            _digest(old),
            tuple(lines),
            tuple(rules[i].shown for i in taken),
        )
        targets = tuple(rules[i].key for i in taken)
        return WriteCommand("unignore", targets, (), False, rules_out=out)

    async def _read_rules(self, masker: Masker, file: Path, data: bytes) -> list[str]:
        """The rules `data` would give as that file, in order. Unmasked: transient."""
        text = await _render_rules(self.chezmoi, masker, file, data)
        return [rule for _, rule in rule_lines(text)]

    async def _take_out(
        self, command: WriteCommand, out: RulesOut, pf: Preflight, mask: Callable[[str], str]
    ) -> CommandResult:
        """Take the lines out, check that only their rules went, then commit."""
        file, masker = out.file, self.masker(pf)
        try:
            old = _rules_file(file)
        except OSError as e:
            return _refused(command, f"can't use {file.name}: {mask(e.strerror or str(e))}")
        if old is None or _digest(old) != out.before:
            return _refused(command, f"{file.name} changed after the preview")
        try:
            left = await self._read_rules(masker, file, old)
        except ChezmoiError as e:
            return _refused(command, f"pre-flight failed: {mask(str(e))}")
        said = dict(rule_lines(os.fsdecode(old)))  # the previewed bytes, so its lines
        gone = {said[i] for i in out.lines}
        if any(left.count(rule) != 1 for rule in gone):
            return _refused(command, f"what {file.name} renders to changed after the preview")
        if self.chezmoi.dry_run:
            return CommandResult(command, "dry run")
        less = [rule for rule in left if rule not in gone]

        async def check() -> _Stopped | None:
            if await self._read_rules(masker, file, _contents(file) or b"") != less:
                return _Stopped("that doesn't take out the rule alone", "", "")
            stopped = await self._unreadable()
            what = "chezmoi can't read its source without the rule"
            return replace(stopped, what=what) if stopped is not None else None

        new = without_lines(old, out.lines)
        return await self._write_rules(command, file, old, new, check, pf, mask)

    async def _ineffective(self, targets: Sequence[Path]) -> _Stopped | None:
        """Why the rules just written don't do their work, or None."""
        try:
            managed = await self.chezmoi.managed()
        except ChezmoiFailed as e:
            why = _first_error(e.stderr) or str(e)
            return _Stopped("chezmoi can't read its source with the rule", why, e.stderr)
        still = sorted(
            m.absolute
            for m in managed.values()
            if any(m.absolute == t or t in m.absolute.parents for t in targets)
        )
        if not still:
            return None
        names = some([display_target(t) for t in still])
        return _Stopped(
            f"chezmoi still manages {names}: another rule wins, such as one starting with !", "", ""
        )

    async def _still_listed(self, targets: Sequence[Path]) -> _Stopped | None:
        """`_ineffective`, for entries that were never managed (spec §6 Adopt)."""
        try:
            await self.chezmoi.managed()  # the check every rule gets: the source still reads
            still = await self.chezmoi.unmanaged(*(t for t in targets if os.path.lexists(t)))
        except ChezmoiFailed as e:
            why = _first_error(e.stderr) or str(e)
            return _Stopped("chezmoi can't read its source with the rule", why, e.stderr)
        if not still:
            return None
        names = some([display_target(t) for t in sorted(still)])
        return _Stopped(
            f"chezmoi doesn't ignore {names}: another rule wins, such as one starting with !",
            "",
            "",
        )

    async def _removed(self) -> frozenset[Path]:
        return frozenset(m.absolute for m in (await self.chezmoi.managed(["remove"])).values())

    async def _not_removed(
        self, targets: Sequence[Path], before: Collection[Path]
    ) -> _Stopped | None:
        """`_ineffective`, for remove rules: chezmoi must now delete each target,
        and nothing else it didn't already (spec §5 *Rules*)."""
        try:
            removed = await self._removed()
        except ChezmoiFailed as e:
            why = _first_error(e.stderr) or str(e)
            return _Stopped("chezmoi can't read its source with the rule", why, e.stderr)
        kept = [t for t in targets if t not in removed]
        if kept:
            names = some([display_target(t) for t in kept])
            return _Stopped(
                f"chezmoi doesn't delete {names}: another rule wins, such as an ignore rule"
                " or one starting with !",
                "",
                "",
            )
        more = sorted(removed - {*before, *targets})
        if more:
            names = some([display_target(t) for t in more])
            return _Stopped(f"chezmoi would also delete {names}", "", "")
        return None

    async def _edit_special(
        self,
        command: WriteCommand,
        pf: Preflight,
        runner: Runner | None,
        env: Mapping[str, str] | None,
        mask: Callable[[str], str],
    ) -> CommandResult:
        """The editor, then the check, then the commit. The user's edit is never undone."""
        path = command.targets[0]
        failed = CommandResult(command, "failed")
        try:
            before = _contents(path)
            done = await (runner or self.chezmoi.runner)(command.argv, env=env)
        except OSError as e:
            return replace(failed, error=f"can't run the editor: {mask(e.strerror or str(e))}")
        failed = replace(failed, returncode=done.returncode)
        kept = "the change is kept, uncommitted"
        try:
            waiting = await self._uncommitted(path, pf)
            changed = _contents(path) != before
            if done.returncode != 0:
                error = f"the editor exited {done.returncode}"
                return replace(failed, error=f"{error}; {kept}" if waiting else error)
            if not changed and not waiting:
                return CommandResult(command, "ok", returncode=0)
            unreadable = await self._unreadable()
        except (ChezmoiError, GitError, OSError) as e:
            return replace(failed, error=f"can't check the edit: {mask(str(e))}; {kept}")
        if unreadable is not None:
            return unreadable.result(failed, mask, kept)
        if pf.auto_commit and waiting:
            stopped = await self._commit(path, pf)
            if stopped is not None:
                return stopped.result(failed, mask)
        return CommandResult(command, "ok", returncode=0)

    async def _uncommitted(self, path: Path, pf: Preflight) -> bool:
        return _in_tree(path, pf.working_tree) in await self.git(pf).porcelain()

    async def _unreadable(self) -> _Stopped | None:
        """Why chezmoi can't read its source, or None. Nothing but `init` reads the
        config template, so a broken one isn't found."""
        try:
            await self.chezmoi.managed()
        except ChezmoiFailed as e:
            why = _first_error(e.stderr) or str(e)
            return _Stopped("chezmoi can't read its source now", why, e.stderr)
        return None

    async def _commit(self, path: Path, pf: Preflight) -> _Stopped | None:
        """Commit that one file as chezmoi would, and push it under `git.autoPush`
        (DEC-23, DEC-43); what stopped it, or None.

        The message is generated against an index of its own, so it names
        only this file whatever else was staged meanwhile, and the commit
        names the path, so it holds nothing else.
        """
        kept = "the change is in the source, uncommitted"
        literal = "--literal-pathspecs"
        git = self.chezmoi.git
        try:
            with tempfile.TemporaryDirectory(prefix="cheztui-") as own:
                env = {"GIT_INDEX_FILE": str(Path(own) / "index")}
                tree = "HEAD" if await self.git(pf).head() is not None else "--empty"
                for args, env_of in (
                    (("read-tree", tree), env),
                    ((literal, "add", "--", str(path)), env),
                    ((literal, "add", "--", str(path)), None),
                ):
                    done = await git(*args, env=env_of)
                    if done.returncode != 0:
                        return _Stopped.by(done, "the commit failed", kept)
                message = await self.chezmoi.commit_message(env=env)
            if message.returncode != 0:
                return _Stopped.by(message, "the commit failed", kept)
            text = os.fsdecode(message.stdout).rstrip("\n")
            done = await git(literal, "commit", "--message", text, "--", str(path))
            if done.returncode != 0:
                return _Stopped.by(done, "the commit failed", kept)
        except (ChezmoiError, GitError, OSError) as e:
            return _Stopped("the commit failed", str(e), str(e), kept)
        if pf.auto_push:
            try:
                done = await git("push")
            except ChezmoiError as e:
                return _Stopped("committed, but the push failed", str(e), str(e))
            if done.returncode != 0:
                return _Stopped.by(done, "committed, but the push failed")
        return None

    # --- Execution (spec §5 Preparation and execution, Diagnostics; DEC-27, DEC-30)

    async def execute(
        self,
        plan: WritePlan,
        *,
        confirmed: bool,
        interactive_runner: Runner | None = None,
        interactive_env: Mapping[str, str] | None = None,
    ) -> WriteResult:
        """Run a prepared plan's commands in order, once each.

        A blocked, failed, unconfirmed or empty plan runs nothing; an
        interactive-only plan needs no confirmation (DEC-4). Each command
        gets a fresh pre-flight first. The first failure or refusal stops
        the rest, keeping earlier results; there is no rollback (DEC-27).
        Cancelling the caller neither kills a started write nor skips its
        result collection.

        Interactive commands (edit, merge) run through `interactive_runner`,
        the front end's terminal runner, with `interactive_env` merged over
        the environment; `chezmoi.py` still builds the argv (spec §10). In
        dry-run mode they never start: chezmoi's `edit --apply --dry-run`
        still edits the source (DEC-29).
        """
        if plan.prefix != tuple(self.chezmoi.argv()):
            raise ValueError("the plan was prepared with other chezmoi flags")
        dry_run = self.chezmoi.dry_run
        refusal = _refusal(plan, confirmed=confirmed)
        if refusal is not None:
            return WriteResult(unrun=plan.commands, refused=refusal, dry_run=dry_run)
        interactive = any(c.interactive for c in plan.commands)
        if interactive and interactive_runner is None and not dry_run:
            raise ValueError("an interactive command needs a runner")
        # Nothing in it waits for chezmoi's lock: the wait couldn't be cancelled, and
        # the command would run on a pre-flight from before it (spec §10).
        ops = self.running(replace(self.chezmoi, lock_wait=0.0))
        task = asyncio.ensure_future(ops._execute(plan, interactive_runner, interactive_env))
        return await _uncancellable(task)

    async def _execute(
        self,
        plan: WritePlan,
        interactive_runner: Runner | None,
        interactive_env: Mapping[str, str] | None,
    ) -> WriteResult:
        async with self._lock:
            results: list[CommandResult] = []
            warning: tuple[str, ...] = ()
            commands = plan.commands
            for i, command in enumerate(commands):
                # First: chezmoi can wait in it, and no check may be older than a wait.
                pf = await self._cant_start(plan, command) or await self._recheck(plan, command)
                if isinstance(pf, CommandResult):
                    results.append(pf)
                    return _result(results, commands[i + 1 :], warning, self.chezmoi.dry_run)
                if pf.warns:
                    warning = pf.stray
                if command.interactive and self.chezmoi.dry_run:
                    # The command that would run, after pre-flight; no commit (DEC-29).
                    results.append(CommandResult(command, "dry run", state="dry run"))
                    continue
                runner = interactive_runner if command.interactive else None
                env = dict(command.env)
                if command.interactive and interactive_env is not None:
                    env.update(interactive_env)
                result = await self._run(plan, command, pf, runner, env or None)
                results.append(result)
                if result.outcome == "failed" or result.reporting_error is not None:
                    return _result(results, commands[i + 1 :], warning, self.chezmoi.dry_run)
            return _result(results, (), warning, self.chezmoi.dry_run)

    async def _cant_start(self, plan: WritePlan, command: WriteCommand) -> CommandResult | None:
        """The refusal of a command while another write holds chezmoi's lock, when it
        would stop half done on it or a check of its own could wait for it (spec §5),
        or of a scripted edit whose target has changed since it was planned (§8)."""
        if command.action not in CHANGES_BEFORE_LOCK and not await self._exact_asks(plan, command):
            return None
        checks = self.running(replace(self.chezmoi, stop_on_lock=True))
        try:
            await sanitized(checks.chezmoi.source_path(), None, whole=True)
            # Ahead of the pre-flight like the lock, since it can meet the lock too.
            drifted = await checks._drifted(command.targets[0]) if command.refuse_drift else None
        except (ChezmoiError, LockHeld) as e:  # masked, or only chezmoi's lock error
            return _refused(command, f"pre-flight failed: {e}")
        return _refused(command, drifted) if drifted else None

    async def _exact_asks(self, plan: WritePlan, command: WriteCommand) -> bool:
        """Whether `_cant_all_be_exact` will ask chezmoi about a pipe or the like,
        with a dry run that commits what is uncommitted once it has the lock."""
        if not _sets_exact(plan, command):
            return False
        for target in command.targets:
            # One that can't be listed is refused, or left alone, without asking.
            with contextlib.suppress(OSError):
                if await asyncio.to_thread(_special_files, target, deep=False):
                    return True
        return False

    async def _recheck(self, plan: WritePlan, command: WriteCommand) -> Preflight | CommandResult:
        """A fresh pre-flight before a command (DEC-27), or the refusal that stops here."""
        try:
            pf = await self.preflight()
        except (ChezmoiError, GitError) as e:  # already masked
            return _refused(command, f"pre-flight failed: {e}")
        if not pf.same_paths(plan.preflight):
            return _refused(command, "chezmoi's source, destination or working tree changed")
        if command.action == "edit-special":
            pf = pf.sparing(command.targets[0])  # DEC-51
        if pf.blocked:
            return _refused(command, "the source tree has uncommitted changes", pf.stray)
        return pf

    async def _run(
        self,
        plan: WritePlan,
        command: WriteCommand,
        pf: Preflight,
        runner: Runner | None,
        env: Mapping[str, str] | None,
    ) -> CommandResult:
        """Run one command between two HEAD snapshots (spec §5; DEC-19, DEC-27)."""
        git = self.git(pf)
        masker = self.masker(pf)
        whole = _masks_whole(plan, command)

        def mask(text: str) -> str:
            return mask_diagnostic(masker, text, whole=whole)

        # The first check that finds the lock held ends them all: another's dry run
        # would come after chezmoi's own second of waiting.
        checks = self.running(replace(self.chezmoi, stop_on_lock=True))
        try:
            if command.action == "destroy":
                # Again, on what is there now: a preview can stay open (DEC-44).
                reasons = await checks._in_the_way(command.targets, pf)
            elif _sets_exact(plan, command):
                reasons = await checks._cant_all_be_exact(command.targets, pf)
            else:
                reasons = {}
            if reasons:
                text = "; ".join(f"{display_target(t)} {why}" for t, why in reasons.items())
                return _refused(command, text)
            if command.action == "add" or (command.rules and command.rules.kinds):
                # Again too: what was unmanaged at the preview may not be now.
                reason = await checks._cant_adopt(command, pf)
                if reason is not None:
                    return _refused(command, reason)
            # After the checks: chezmoi may have waited in one for another's commit.
            before = await git.head()
        except (ChezmoiError, GitError, LockHeld) as e:
            return _refused(command, f"pre-flight failed: {mask(str(e))}")
        if command.action == "edit-special":
            result = await self._edit_special(command, pf, runner, env, mask)
            result = await self._collect(result, git, before, mask)
            return _own_state(result, command.targets[0], pf)
        if command.rules is not None:
            result = await self._add_rules(command, command.rules, pf, mask)
            if result.outcome == "refused":
                return result
            result = await self._collect(result, git, before, mask)
            return _own_state(result, command.rules.file, pf)
        if command.rules_out is not None:
            result = await self._take_out(command, command.rules_out, pf, mask)
            if result.outcome == "refused":
                return result
            result = await self._collect(result, git, before, mask)
            return _own_state(result, command.rules_out.file, pf)
        if self._stopped:
            return _refused(command, STOPPED_FIRST)
        args = command.argv[len(plan.prefix) :]
        try:
            done = await self.chezmoi.run(*args, check=False, runner=runner, env=env)
        except ChezmoiError as e:
            result = CommandResult(command, "failed", error=mask(str(e)))
        else:
            stderr = _decode(done.stderr)
            failed = done.returncode != 0
            error = short_error(stderr, action_name(command.action), done.returncode)
            if command.action == "edit" and not command.interactive:
                editor_errors = [
                    s.strip()
                    for s in stderr.splitlines()
                    if s.strip().startswith("cheztui _editor:")
                ]
                if editor_errors:
                    error = editor_errors[-1]
            no_terminal = _no_terminal(stderr) if failed and self._guard is not None else None
            result = CommandResult(
                command,
                "failed" if failed else "dry run" if self.chezmoi.dry_run else "ok",
                returncode=done.returncode,
                stdout=mask(_decode(done.stdout)),
                stderr=mask(stderr),
                error=(no_terminal or mask(error)) if failed else None,
            )
            del done, stderr  # raw output stays transient (DEC-30)
        return await self._collect(result, git, before, mask)

    async def _collect(
        self,
        result: CommandResult,
        git: Git,
        before: Commit | None,
        mask: Callable[[str], str],
    ) -> CommandResult:
        """HEAD after the command, push state and stray files, never fetching (DEC-19)."""
        try:
            after = await git.head()
            stray = tuple(await git.porcelain())
            changed = after is not None and (before is None or after.sha != before.sha)
            commit = after if changed else None
            pushed = await git.upstream_contains(commit.sha) if commit is not None else None
        except GitError as e:
            # The command ran; only reading its result failed (spec §5).
            return replace(result, reporting_error=mask(str(e)))
        state: CommitState = (
            "committed"
            if commit is not None
            else "dry run"
            if self.chezmoi.dry_run
            else "not committed"
            if stray
            else "no commit"
        )
        return replace(result, commit=commit, pushed=pushed, state=state, stray=stray)


@dataclass(frozen=True)
class _Stopped:
    """What stopped a special file's write. `why` and `output` are unmasked: transient (DEC-30)."""

    what: str
    why: str
    output: str
    then: str = ""  # what is on disk and what is committed

    @classmethod
    def by(cls, done: Completed, what: str, then: str = "") -> _Stopped:
        # chezmoi adds a last line of its own, which says only that git failed.
        lines = [
            line.strip()
            for output in (done.stdout, done.stderr)
            for line in _decode(output).splitlines()
            if line.strip() and not _GIT_EXIT.match(line)
        ]
        why = lines[-1] if lines else f"exit status {done.returncode}"
        return cls(what, why, _decode(done.stderr) + _decode(done.stdout), then)

    def result(
        self, failed: CommandResult, mask: Callable[[str], str], then: str = ""
    ) -> CommandResult:
        """The failure, with only what came from a command masked."""
        then = then or self.then
        error = self.what + (f": {mask(self.why)}" if self.why else "")
        error += f"; {then}" if then else ""
        return replace(failed, error=error, stderr=mask(self.output))


_GIT_EXIT = re.compile(r"chezmoi: .*exit status \d+$")


def _first_error(stderr: str) -> str:
    """chezmoi's own error line: some go on over several lines, quoting the file."""
    return next(
        (
            line.removeprefix("chezmoi: ").strip()
            for line in stderr.splitlines()
            if line.startswith("chezmoi: ") and not line.startswith("chezmoi: warning:")
        ),
        "",
    )


def _contents(path: Path) -> bytes | None:
    """The file's bytes, or None when there is none."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _rules_file(path: Path) -> bytes | None:
    """`_contents`, but only of a regular file: writing would follow a symlink, and
    reading a pipe would wait for ever."""
    if path.is_symlink():
        raise OSError(errno.ELOOP, "it is a symlink")
    if unmanaged_kind(path) not in ("file", None):
        raise OSError(errno.EINVAL, "it isn't a regular file")
    return _contents(path)


def _digest(data: bytes | None) -> str | None:
    return None if data is None else _sha256(data)


def _put_back(file: Path, old: bytes | None, new: bytes) -> str:
    """Undo a change of rules, byte for byte, and say what is on disk.

    A file someone else has changed since is theirs, and left alone.
    """
    try:
        now = _contents(file)
        # A write that failed part-way leaves the start of `new`.
        if now is not None and not new.startswith(now):
            return f"{file.name} changed meanwhile, so it is left as it is now, uncommitted"
        if old is None:
            file.unlink(missing_ok=True)
        elif now != old:
            file.write_bytes(old)
    except OSError as e:
        return f"putting {file.name} back failed: {e.strerror}"
    return f"{file.name} is as it was"


def _in_tree(path: Path, working_tree: Path) -> str:
    """`path` as git's porcelain names it, a symlink above either resolved."""
    return os.path.relpath(path.parent.resolve() / path.name, working_tree.resolve())


def _own_state(result: CommandResult, path: Path, pf: Preflight) -> CommandResult:
    """`not committed` is about the special file, not other stray ones."""
    if result.state == "not committed" and _in_tree(path, pf.working_tree) not in result.stray:
        return replace(result, state="no commit")
    return result


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _action_row(row: ActionRow) -> ActionRow:
    """A drifted managed entry acts as its Drift row."""
    return row.row if isinstance(row, FileEntry) and row.row is not None else row


def _deduplicated(rows: Sequence[ActionRow]) -> list[ActionRow]:
    """One row per target, in Drift order, then what is in sync (spec §5)."""

    def order(row: ActionRow) -> tuple[int, str]:
        if isinstance(row, DriftRow):
            return _drift_order(row)
        return (len(_DIRECTION_ORDER), str(row.target))

    return sorted({r.target: _action_row(r) for r in reversed(rows)}.values(), key=order)


def drifted(row: ActionRow) -> bool:
    return isinstance(_action_row(row), DriftRow)


def eligibility(action: Action, row: ActionRow | UnmanagedEntry) -> str | None:
    """Why `action` can't take `row`, or None (spec §5 Drift command plans, §6; DEC-28).

    From chezmoi's metadata and the destination's file type, never from
    source names (DEC-13, DEC-15). An entry in sync has nothing to apply,
    re-add or merge (DEC-48).
    """
    if action == "ignore":
        return "its name has a line break" if "\n" in str(row.target) else None
    if isinstance(row, UnmanagedEntry):
        assert action in ("add", "remove"), action
        if action == "remove" and "\n" in str(row.target):
            return "its name has a line break"
        return "not a file, a directory or a symlink" if row.kind == "other" else None
    if action == "chattr":
        return _attributes_eligibility(row)
    row = _action_row(row)
    if isinstance(row, FileEntry) and action in ("apply", "re-add", "merge"):
        return "in sync"
    if action == "apply":
        return None
    if "ext" in row.tags:
        return "an external"
    if row.source is None:
        return "no source"
    if action in ("forget", "destroy"):
        return None
    if row.kind is None:
        return "no target-state entry"
    if row.kind == "script":
        return "a script"
    if action in ONE_TARGET:
        return None if row.kind in ("file", "symlink") else f"not a file or symlink ({row.kind})"
    assert isinstance(row, DriftRow)  # re-add and merge: an entry in sync left above
    if row.kind == "dir":
        return "a directory"
    if row.kind == "symlink":
        return "a symlink"
    if row.kind != "file":
        return f"not a regular file ({row.kind})"
    if row.columns[0] == "D":
        return "target deleted"
    try:
        mode = os.lstat(row.target).st_mode
    except FileNotFoundError:
        return "target deleted"
    if not stat.S_ISREG(mode):
        return "target isn't a regular file"
    if action == "re-add" and "tmpl" in row.tags:
        return "a template"
    return None


def special_eligibility(file: SpecialFile) -> str | None:
    """Why a special file can't be edited, or None: git keeps a symlink, not what it points at."""
    return "a symlink" if file.path.is_symlink() else None


def _attributes_eligibility(row: ActionRow) -> str | None:
    """Why the attribute picker can't take `row`, or None (spec §6 Files *Attributes*)."""
    if "ext" in row.tags:
        return "an external"
    if row.source is None:
        return "no source"
    if row.kind == "remove":
        return "removed by a rule"
    return None


def _attribute_entry(row: FileEntry) -> WriteEntry:
    excluded = eligibility("chattr", row)
    return WriteEntry(
        target=row.target,
        source=row.source,
        action="chattr",
        selected=excluded is None,
        excluded=excluded,
        direction=row.drift,
    )


def _ignore_entry(row: FileEntry) -> WriteEntry:
    excluded = eligibility("ignore", row)
    return WriteEntry(
        target=row.target,
        source=row.source,
        action="ignore",
        selected=excluded is None,
        excluded=excluded,
        direction=row.drift,
    )


def _left_out(entry: WriteEntry, reason: str) -> WriteEntry:
    return replace(entry, selected=False, excluded=reason, implied_by=None)


def _added(entries: Iterable[WriteEntry]) -> tuple[Path, ...]:
    """The targets a command names: neither left out nor inside another."""
    return tuple(e.target for e in entries if e.excluded is None and e.implied_by is None)


def _add_arguments(flags: Collection[AddFlag]) -> tuple[str, ...]:
    """`chezmoi add`'s arguments. chezmoi refuses `--follow` along with adding
    recursively when it also adds the parents; a followed link is one file."""
    arguments = tuple(f"--{flag}" for flag in ADD_FLAGS if flag in flags)
    return (*arguments, "--recursive=false") if "follow" in flags else arguments


def _takes(target: Path, own: Collection[Path], pf: Preflight) -> set[AddFlag]:
    """The flags the entry on disk can take (spec §6 Adopt *Add's flags*, DEC-52)."""
    kind = unmanaged_kind(target)
    if kind == "file":
        return set(FILE_FLAGS)
    if kind == "dir":
        return {*FILE_FLAGS, "exact"} if _parent_managed(target, own, pf) else set(FILE_FLAGS)
    # Not `Path.is_file`, which raises where the way to the file can't be searched.
    if kind == "symlink" and os.path.isfile(target):  # noqa: PTH113
        return {*FILE_FLAGS, "follow"}
    return set()


def _through_a_symlink(target: Path, dest_dir: Path) -> str | None:
    """Why chezmoi can't write `target`: a directory above it, below the
    destination, is a symlink. None when there is none."""
    for path in reversed(target.parents):
        if path != dest_dir and path.is_relative_to(dest_dir) and unmanaged_kind(path) == "symlink":
            return f"reached through a symlink: {display_target(path)}"
    return None


def _deleted_by_a_rule(target: Path, removed: Collection[Path]) -> str:
    """Why chezmoi can't take `target` (DEC-53)."""
    name = display_target(target)
    above = _inside(target, removed)
    if above is None:
        return f"chezmoi deletes {name} on its next apply, because of a rule in .chezmoiremove"
    return (
        f"{name} is in {display_target(above)}, which chezmoi deletes on its next apply,"
        " because of a rule in .chezmoiremove"
    )


def _holds_the_source(target: Path, pf: Preflight) -> str | None:
    """Why no rule may delete `target`: chezmoi obeys one that deletes its own
    source, or the whole destination (DEC-54).

    The way to the source counts as chezmoi is given it, symlinks included: on
    another machine, the same path may be the source itself.
    """
    if target == pf.dest_dir:
        return "the whole destination"
    # By identity: the path chezmoi is given may differ in case from the one on disk.
    above = {_identity(p) for p in Path(os.path.realpath(target.parent), "x").parents}
    for own in (pf.source_dir, pf.working_tree):
        if _identity(target) in _way_to(own) or _identity(Path(os.path.realpath(own))) in above:
            return "it would delete chezmoi's source on every machine"
    return None


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        found = path.lstat()
    except OSError:
        return None
    return found.st_dev, found.st_ino


def _way_to(path: Path) -> set[tuple[int, int]]:
    """Everything passed through to reach `path`, itself included: each directory,
    each symlink, and the way to what it points at."""
    way = set()
    at, links = Path("/"), 0
    left = list(reversed(path.parts))
    while left:
        part = left.pop()
        if part == "..":
            at = at.parent
            continue
        at /= part
        identity = _identity(at)
        if identity is None:
            break
        way.add(identity)
        if at.is_symlink():
            links += 1
            if links > 40:  # a loop; the system gives up there too
                break
            left += reversed(at.readlink().parts)
            at = at.parent
    return way


def _special_files(directory: Path, *, deep: bool) -> list[Path]:
    """The pipes, sockets and devices in a directory, or at any depth; one that
    can't be listed raises."""

    def fail(error: OSError) -> None:
        raise error

    return [
        path
        for root, _, files in islice(
            os.walk(directory, onerror=fail, followlinks=False), None if deep else 1
        )
        for path in (Path(root) / name for name in files)
        if unmanaged_kind(path) == "other"
    ]


def _parent_managed(target: Path, own: Collection[Path], pf: Preflight) -> bool:
    return target.parent == pf.dest_dir or target.parent in own


def _always_masked(target: Path, masker: Masker, follow: bool) -> list[Path]:
    """The files adding `target` would read that `always_mask` covers, or `target`
    itself for one behind a followed symlink; ignored ones included."""
    if masker.masks_whole(target):
        return [target]
    if target.is_symlink():
        behind = _behind(target, masker.home) if follow else ()
        return [target] if any(map(masker.masks_whole, behind)) else []
    if not target.is_dir():
        return []
    return [
        path
        for root, _, files in os.walk(target, followlinks=False)
        for path in (Path(root) / name for name in files)
        if masker.masks_whole(path) and unmanaged_kind(path) == "file"
    ]


def _behind(link: Path, dest_dir: Path) -> list[Path]:
    """Every path a symlink, or one above it, goes through to its file, as the globs
    would name it."""
    found = []
    path = link
    for _ in range(40):  # a loop ends too; the kernel gives up about there
        try:
            path = Path(os.path.normpath(path.parent / path.readlink()))
        except OSError:
            break
        found.append(path)
    real = link.resolve()
    found.append(real)
    home = dest_dir.resolve()
    if real.is_relative_to(home):  # the destination itself reached through a symlink
        found.append(dest_dir / real.relative_to(home))
    return found


# A name can hold a line break or `:1: `, so the path is whatever comes before the last place.
_SECRET_FOUND = re.compile(r"chezmoi: (/.*):(\d+): ([^\n]*)", re.DOTALL)
_WARNING = "chezmoi: warning: "
_IGNORING = f"{_WARNING}ignoring "


@dataclass(frozen=True)
class _AddWarnings:
    """What `chezmoi add` says on stderr. Unmasked: transient (DEC-30)."""

    secrets: list[str] = field(default_factory=list)  # by place, with the rule that matched
    ignored: list[str] = field(default_factory=list)  # the names it leaves out
    other: list[str] = field(default_factory=list)
    unplaced: int = 0  # messages of no known form: one may be a secret found


def _add_warnings(stderr: str, target: Path) -> _AddWarnings:
    """Cut where a line starts with `chezmoi: `, never with `splitlines()`: a
    message goes on over several lines when the name in it does. A name holding
    that very start still cuts one in two, and neither half is then placed."""
    said = _AddWarnings()
    unplaced = 0
    for message in re.split(r"\n(?=chezmoi: )", stderr.removesuffix("\n")):
        found = _SECRET_FOUND.fullmatch(message)
        if found is not None:
            path = Path(found[1])
            inside = path != target and path.is_relative_to(target)
            place = f"{_one_line(str(path.relative_to(target)))} line" if inside else "line"
            said.secrets.append(f"{place} {found[2]} ({found[3].strip()})")
        elif message.startswith(_IGNORING):
            said.ignored.append(_one_line(Path(message.removeprefix(_IGNORING)).name))
        elif message.strip():
            unplaced += not message.startswith(_WARNING)
            lines = message.removeprefix("chezmoi: ").splitlines()
            said.other.extend(line.strip() for line in lines if line.strip())
    return replace(said, unplaced=unplaced)


def _one_line(name: str) -> str:
    return " ".join(name.splitlines())


def _few(lines: Sequence[str], limit: int = 5) -> list[str]:
    more = len(lines) - limit
    return [*lines[:limit], *([f"and {more} more warnings"] if more > 0 else [])]


def _everything_in(directory: Path) -> str:
    """What goes with an ignored directory."""
    try:
        names = sorted(p.name for p in directory.iterdir())
    except OSError:
        names = []
    return "with everything in it" + (f": {some(names)}" if names else "")


def _by_target(rows: Sequence[FileEntry]) -> list[FileEntry]:
    return sorted({r.target: r for r in rows}.values(), key=lambda r: str(r.target))


def _all_or_none(values: Sequence[bool]) -> bool | None:
    """The one value they share, or None when they differ."""
    return values[0] if len(set(values)) == 1 else None


def _modifiers(changes: Mapping[Attribute, bool]) -> str:
    """`chattr`'s argument: what is unset first, so that `-once,+onchange` ends as onchange."""
    return ",".join(
        [f"-{a}" for a, on in changes.items() if not on]
        + [f"+{a}" for a, on in changes.items() if on]
    )


def _not_in(top: Path, kept: Collection[Path | None]) -> list[Path]:
    """What is under `top` on disk but not in `kept`, a directory as one entry.

    Nothing when `top` isn't a directory; symlinks aren't followed. A
    directory that can't be read raises.
    """
    try:
        if not stat.S_ISDIR(os.lstat(top).st_mode):
            return []
    except (FileNotFoundError, NotADirectoryError):
        return []
    found: list[Path] = []
    with os.scandir(top) as children:
        paths = sorted(Path(child.path) for child in children)
    for path in paths:
        found += _not_in(path, kept) if path in kept else [path]
    return found


def _is_real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def some(names: Sequence[str], limit: int = 5) -> str:
    """The first few names, and how many more there are."""
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


def _deletes(row: DriftRow) -> bool:
    """Whether applying the row deletes the target: a `D` in chezmoi's second column."""
    return row.columns[1] == "D"


def _entry(action: Action, row: ActionRow, ticked: set[Path] | None) -> WriteEntry:
    excluded = eligibility(action, row)
    direction = row.direction if isinstance(row, DriftRow) else None
    return WriteEntry(
        target=row.target,
        source=row.source,
        action=action,
        selected=excluded is None and (ticked is None or row.target in ticked),
        # Warned whatever the row's default fix (spec §5, DEC-16).
        overwrites=action == "apply" and direction in ("you", "both"),
        deletes=action == "apply" and isinstance(row, DriftRow) and _deletes(row),
        excluded=excluded,
        direction=direction,
    )


def _preview_rule(entry: WriteEntry, entries: Sequence[WriteEntry]) -> tuple[bool, bool]:
    """(whole, never_mask) for an entry's preview.

    A forgotten directory's diff covers its descendants: whole if any needs
    it, else line level without `never_mask` (spec §5).
    """
    group = [e for e in entries if e.implied_by == entry.target]
    if not group:
        return bool(entry.masking), True
    return any(e.masking for e in (entry, *group)), False


def _arguments(action: Action, modifiers: str, flags: tuple[str, ...] = ()) -> tuple[str, ...]:
    """A command's arguments before its targets; `-x` modifiers need the `--` (spec §5)."""
    return (*ACTION_ARGS[action], *flags, *(("--", modifiers) if action == "chattr" else ()))


def _commands(
    entries: Iterable[WriteEntry],
    prefix: tuple[str, ...],
    modifiers: str = "",
    flags: tuple[str, ...] = (),
) -> tuple[WriteCommand, ...]:
    """One command per action group, naming only its selected targets (DEC-28)."""
    groups: dict[Action, list[Path]] = {}
    for e in entries:
        targets = groups.setdefault(e.action, [])
        if e.selected and e.excluded is None and e.implied_by is None:
            targets.append(e.target)
    commands = []
    for action, targets in groups.items():
        # An empty group never becomes an unscoped chezmoi call.
        batches = [[t] for t in targets] if action in ONE_TARGET else [targets] if targets else []
        commands += [
            WriteCommand(
                action,
                tuple(batch),
                (*prefix, *_arguments(action, modifiers, flags), *map(str, batch)),
                action in INTERACTIVE,
            )
            for batch in batches
        ]
    return tuple(commands)


def _refusal(plan: WritePlan, *, confirmed: bool) -> str | None:
    """Why a plan can't start, or None (spec §5, DEC-27)."""
    if plan.preflight.blocked:
        return "the source tree has uncommitted changes"
    if plan.error is not None:
        return "the preview failed"
    if not plan.commands:
        return "nothing is selected"
    if plan.needs_confirmation and not confirmed:
        return "not confirmed"
    return None


def _refused(command: WriteCommand, reason: str, stray: tuple[str, ...] = ()) -> CommandResult:
    """A command that didn't run: nothing it would write has changed."""
    return CommandResult(command, "refused", error=reason, stray=stray)


def _sets_exact(plan: WritePlan, command: WriteCommand) -> bool:
    return command.action == "chattr" and "+exact" in plan.modifiers.split(",")


def _masks_whole(plan: WritePlan, command: WriteCommand) -> bool:
    """Grouped output is masked whole if any affected target needs it (DEC-30)."""
    targets = set(command.targets)
    return any(e.masking for e in plan.entries if e.target in targets or e.implied_by in targets)


def _result(
    results: Sequence[CommandResult],
    unrun: Sequence[WriteCommand],
    warning: tuple[str, ...],
    dry_run: bool,
) -> WriteResult:
    return WriteResult(
        results=tuple(results),
        unrun=tuple(unrun),
        warning=warning,
        dry_run=dry_run,
        # Any attempted command means views refresh, failure included (spec §5).
        refresh=any(r.outcome != "refused" for r in results),
    )


async def _uncancellable(task: asyncio.Future[_T]) -> _T:
    """Await a write; a cancelled caller still waits for it to finish (spec §5, DEC-27)."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        raise
