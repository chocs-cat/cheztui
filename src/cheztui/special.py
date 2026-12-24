"""chezmoi's special files and the rules cheztui writes in them
(spec §5 *Special files*, §6 Files, Adopt; DEC-13, DEC-43, DEC-53).

No chezmoi call here: finding the files by name, a rule's text, the bytes with
rules added, and the editor's argv. `ops.py` owns when they are read, checked,
written and committed.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

IGNORE = ".chezmoiignore"
REMOVE = ".chezmoiremove"

# In any directory chezmoi reads; the config template in the source root alone.
_FILE = re.compile(
    r"\.chezmoi(?:(?:ignore|remove)(?:\.tmpl)?|external\.\w+(?:\.tmpl)?|data\.\w+|version)"
)
_CONFIG_TEMPLATE = re.compile(r"\.chezmoi\.\w+\.tmpl")
_DIRS = frozenset(
    {".chezmoidata", ".chezmoiexternals", ".chezmoiscripts", ".chezmoitemplates"},
)


@dataclass(frozen=True)
class SpecialFile:
    path: Path
    relative: str  # under the source root, `/`-separated


def find(root: Path) -> tuple[SpecialFile, ...]:
    """The special files under the source root, by relative path.

    As chezmoi does, it looks in no other directory whose name starts with a
    dot, and follows no symlink to a directory. One that can't be read is
    passed over: chezmoi itself reports it.
    """
    found = _files(root, inside=False, top=True)
    return tuple(
        SpecialFile(path, path.relative_to(root).as_posix())
        for path in sorted(found, key=lambda p: p.relative_to(root).parts)
    )


def _files(directory: Path, *, inside: bool, top: bool = False) -> Iterator[Path]:
    try:
        with os.scandir(directory) as children:
            entries = list(children)
    except OSError:
        return
    for entry in entries:
        path = Path(entry.path)
        name = entry.name
        if entry.is_dir(follow_symlinks=False):
            if inside or name in _DIRS:
                yield from _files(path, inside=True)
            elif not name.startswith("."):
                yield from _files(path, inside=False)
        elif entry.is_file() and (
            inside or _FILE.fullmatch(name) or (top and _CONFIG_TEMPLATE.fullmatch(name))
        ):
            yield path


def ignore_files(files: Iterable[SpecialFile]) -> tuple[SpecialFile, ...]:
    """Those chezmoi reads ignore rules from: not one kept among templates or data."""
    return tuple(
        f
        for f in files
        if f.path.name in (IGNORE, f"{IGNORE}.tmpl")
        and not _DIRS.intersection(f.relative.split("/")[:-1])
    )


def has_remove_rules(files: Iterable[SpecialFile]) -> bool:
    """Whether a remove rule can be in effect: one of the files is for them."""
    return any(f.path.name in (REMOVE, f"{REMOVE}.tmpl") for f in files)


def rules_file(root: Path, name: str) -> Path:
    """The source root's file for rules: `name`, unless only its `.tmpl` form is there."""
    plain, template = root / name, root / f"{name}.tmpl"
    return template if os.path.lexists(template) and not os.path.lexists(plain) else plain


def rule(relative: str, *, everything_in_it: bool = False) -> str:
    """The pattern matching that one path, or a directory and everything in it.

    `dir/**` also matches `dir`, and unlike `dir` takes an external inside
    it. Escaping each brace also keeps `{{` out of a file chezmoi reads as a
    template. chezmoi trims a line's ends, so a space there goes in brackets.
    """
    if "\n" in relative:
        raise ValueError("a rule can't hold a line break")
    chars = ["\\" + c if c in "\\*?[]{}!#" else c for c in relative]
    ends = {0} if everything_in_it else {0, len(chars) - 1}
    for i in ends:
        if chars[i].isspace():
            chars[i] = f"[{chars[i]}]"
    return "".join(chars) + ("/**" if everything_in_it else "")


def remove_rule(relative: str) -> str:
    """The `.chezmoiremove` pattern matching that one path (DEC-53).

    chezmoi undoes a backslash there only in a path component that also holds
    one of `*?[{`, so whatever isn't one of those is escaped inside brackets.
    A brace can't be: chezmoi pairs those up without looking at brackets.
    """
    if "\n" in relative:
        raise ValueError("a rule can't hold a line break")
    chars = ["\\" + c if c in "*?[{" else f"[\\{c}]" if c in "\\]}!#" else c for c in relative]
    for i in {0, len(chars) - 1}:
        if relative[i].isspace():
            chars[i] = f"[{relative[i]}]"
    return "".join(chars)


# As chezmoi's own code has them: a comment starts the line or follows a space,
# and Go's idea of a space, which isn't Python's, is trimmed from the ends.
_COMMENT = re.compile(r"(?:\A|[\t\n\f\r ]+)#.*\Z")
_SPACE = "\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" + "".join(
    map(chr, range(0x2000, 0x200B))
)


def rule_on(line: str) -> str:
    """The rule chezmoi reads on a line of a rendered rules file, or nothing."""
    return _COMMENT.sub("", line.removesuffix("\r")).strip(_SPACE)


def rule_lines(text: str) -> list[tuple[int, str]]:
    """Each rule with its line's index. Lines end at `\\n` alone, as for chezmoi."""
    found = ((i, rule_on(line)) for i, line in enumerate(text.split("\n")))
    return [(i, r) for i, r in found if r]


def without_lines(old: bytes, lines: Collection[int]) -> bytes:
    """The file less those lines, by index, each with its ending."""
    kept = re.findall(rb"[^\n]*\n|[^\n]+", old)
    return b"".join(line for i, line in enumerate(kept) if i not in lines)


def with_rules(old: bytes, rules: Sequence[str]) -> bytes:
    """The file with each rule on a line of its own at the end."""
    start = b"\n" if old and not old.endswith(b"\n") else b""
    return old + start + b"".join(os.fsencode(r) + b"\n" for r in rules)


def editor_argv(
    path: Path, command: str, args: Sequence[str], environ: Mapping[str, str]
) -> tuple[str, ...]:
    """The editor `chezmoi edit` would open on `path`.

    `edit.command` is one program; without it, `$VISUAL` or `$EDITOR` is a
    program or a shell command line. `edit.args` follow either.
    """
    rest = (*args, str(path))
    if command:
        return (command, *rest)
    editor = environ.get("VISUAL") or environ.get("EDITOR") or "vi"
    if re.search(r"\s", editor) and shutil.which(editor) is None:
        return ("sh", "-c", f'{editor} "$@"', "sh", *rest)
    return (editor, *rest)
